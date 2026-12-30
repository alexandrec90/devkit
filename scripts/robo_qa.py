#!/usr/bin/env python3
"""Robo QA: once what merged has passed every test, a session validates what it really does.

**The gap this closes.** The tiers test what the code says it does. They do not test
whether the change does what the person asked for, on the real machine with real
content. tvshell's volume fix passed every tier and a tone test, and the owner heard no
difference: music stayed 5.4 LU over dialogue. A fixer that grades its own fix reads
that as done.

So for each project this machine tests (`e2e-pass.tested_here`), every half-hourly fire
of `devkit-local-e2e` calls `tend`:

1. **Wait for green** (`green_target`). The commit to QA is the newest one every tier has
   passed at or past: the default branch's PR Gate, and each local tier with a result
   here (`e2e_results.E2E`, `MEDIUM`, `HEALTH`), and the deploy that installed it here
   (`deploy_merged`). A tier or deploy that is red holds QA: its fixer goes first. One
   with no result for the project does not apply to it.
2. **Gather what merged** since the last QA'd commit (`merged_prs`), each PR by its
   squash subject's `(#N)`, less bookkeeping: tidy commits, releases, devkit adoptions,
   Dependabot (`bookkeeping`). A batch of only those is QA'd by moving on.
   So is a batch of only tests, checks and prose (`unseen`), and devkit is never QA'd.
3. **One QA session per project a day** (`QA_EVERY`, `brief`), inside the day's budget for
   every automated session (`session_budget.py`), in a fresh tree of the project on a
   new branch, with every PR's title and description. It validates real behaviour as a
   QA would: it runs what was installed and uses it, and it measures on real content.
   It records `verdict pass` or `verdict fail`. On a fail it also writes the acceptance
   check for what it found (`.claude/rules/local-e2e.md`), fixes it, and writes an intent
   that the fix pass ships.
4. **The fix goes back to step one.** It merges, every tier runs again, and once a commit
   holding the fix is green (`fix_merged`), a *new* QA session takes the batch again, the
   fix included. The QA that wrote a fix never grades it. A fix that has not merged
   within `FIX_DEADLINE` is waited for no longer: any newer green commit is judged.
5. **The second failed round** (`MAX_ROUNDS`) is reported: it stays on devkit's dashboard
   (`qa_state.view`) until dismissed and is a notice there (`notices.py`), and QA moves on
   from that batch. A session that could not be started is reported once and tried
   again on every fire: the batch is not QA'd until one runs.

A QA session that records nothing within `QA_DEADLINE` has failed its round. Sessions
are sent only where `devkit.fixPass` is `dispatch`, the machine's consent to spend them.

**A QA holds the acceptance checks its batch changed** (`take_checks`), by the claim the
fix pass takes before it sends a fixer at one, so the two never fix one check at once.

**The owner is not disturbed.** The brief has the session ask `owner_presence.py` before
any step that shows or sounds: a controller or a film is somebody at the PC too.

**Evidence that does not exist yet is deferred, not failed** (`defer`). Some promises
show only over time: a collector's next scheduled run, logs that build up through the
owner's use, a day of real data. A session that could only fail those would send a
fixer at a change that is right, so it may instead write the acceptance check that will
see it (`checks/<id>.toml`, `.claude/rules/local-e2e.md`), ship it, and record
`verdict defer --check <id>`. The batch is then QA'd through, so later merges are not
held behind a wait of days, and it moves to `State.deferred`. Every fire reads each
check's state off `acceptance.py` on this machine (`settle`): all passed is the batch's
pass; one `reported`, which is acceptance's own `MAX_FAILS` with its fixer
loop in between, is the batch's fail, reported. Two clocks keep the wait from being a
silent forever: a check that has not reached this machine's health run within
`DEFER_ARRIVAL` (its PR never merged, or `on` names another PC), and any batch still
unjudged at `DEFER_DEADLINE`, are reported fails.

    robo_qa.py verdict <project> pass|fail --why "..."   # the QA session's last step
    robo_qa.py verdict <project> defer --check <id> --why "..."
    robo_qa.py list                                      # every project's QA
    robo_qa.py dismiss <project>                         # clear its reports

Tested in `tests/test_robo_qa.py`.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import re
import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import acceptance
import agent_models
import agent_tabs
import deploy_merged
import e2e_results
import fix_checks
import fix_loop
import fix_reports

# Here and not in `open_session`: the checkout moves under a running job, and new modules
# imported late over old ones crash it (7e6d7173, `tests/test_job_imports.py`).
import fix_send
import fix_trees
import gate_evidence
import job_claims
import notices
import owner_presence
import project_registry
import qa_state
import session_budget
import sweep
import task_branch as tb
import utf8_console
from qa_state import FIXING, IDLE, QA, State

REPO_ROOT = Path(__file__).resolve().parents[1]

MAX_ROUNDS = 2
# One session a project a day, over everything that merged since the last.
QA_EVERY = _dt.timedelta(days=1)
# Never QA'd: its changes are the harness's own, which its suites and the projects test. Of
# the 69 PRs QA merged in the week of 2026-12-22, 23 were to devkit, each a new batch to QA.
NOT_QAD = frozenset({"devkit"})
# A path no use of the project shows (`unseen`).
UNSEEN = re.compile(r"(^|/)(tests?|checks|\.github|\.claude|\.agents)/|\.(test|spec)\.\w+$|\.md$")
QA_DEADLINE = _dt.timedelta(hours=6)
# How long after its dispatch a failing session's fix is waited for. A fix that lands in
# another repository, or never, has no PR here to see.
FIX_DEADLINE = _dt.timedelta(days=1)
NO_VERDICT = "the QA session recorded no verdict"
# The local tiers whose result counts, where one exists for the project.
TIERS = (e2e_results.E2E, e2e_results.MEDIUM, e2e_results.HEALTH)
# A squash merge's subject ends with its PR number.
SUBJECT_PR = re.compile(r"\(#(\d+)\)\s*$")
# The line a PR that fixes, finishes or redoes an earlier one carries.
FOLLOWS = re.compile(r"^\s*Follows:\s*#(\d+)", re.MULTILINE | re.IGNORECASE)
PR_FIELDS = "number,title,body,url,headRefName,author"
BODY_LIMIT = 2000
PASS, FAIL, DEFER = "pass", "fail", "defer"
DISPATCH = "dispatch"
# A deferred check must reach this machine's health run within this: its PR merged, the
# tiers passed, and a fire read it.
DEFER_ARRIVAL = _dt.timedelta(days=2)
# The backstop past acceptance's own clocks (the longest `case_days`, `MAX_FAILS`): a wait
# must end.
DEFER_DEADLINE = _dt.timedelta(days=acceptance.MAX_CASE_DAYS + 7)

Git = sweep.Git
# `(project, checkout, base, prompt)` -> `(exit code, the tree, what it said)`.
Launch = Callable[[str, Path, str, str], tuple[int, str, str]]
Notify = Callable[[str, str], object]


def _stamp(now: _dt.datetime) -> str:
    return now.isoformat(timespec="seconds")


def _time(stamp: str) -> _dt.datetime | None:
    try:
        return _dt.datetime.fromisoformat(stamp) if stamp else None
    except ValueError:
        return None


def _ok(done: object) -> bool:
    return done is not None and getattr(done, "returncode", 1) == 0


def _out(done: object) -> str:
    return str(getattr(done, "stdout", "") or "").strip()


# --- 1. green --------------------------------------------------------------------------------


def tier_shas(project: str, root: Path = REPO_ROOT) -> tuple[list[str], str]:
    """`(the commits each local tier passed, why QA waits)`: a red tier holds it.

    So does a red deploy: QA uses what is installed, and pathswitch's QA was sent at an
    install three merges old while every deploy since had failed (26344b11). A green one
    counts like a tier, so the commit QA'd is one this machine has installed."""
    shas = []
    for tier in TIERS:
        result = e2e_results.read(project, root, tier)
        if result is None or result.status == e2e_results.SKIPPED:
            continue
        if result.status == e2e_results.FAILED:
            return [], f"{tier.workflow} is red at {result.sha[:9]}"
        shas.append(result.sha)
    deployed = deploy_merged.read(project, root)
    if deployed is not None and deployed.status == deploy_merged.FAILED:
        return [], f"the deploy is red at {deployed.sha[:9]}"
    if deployed is not None:
        shas.append(deployed.sha)
    return shas, ""


def gate_sha(gh: Git, base: str) -> tuple[str, str]:
    """`(the commit the newest judging PR Gate run passed, why QA waits)`. A project
    with no gate runs at all has no gate to wait for: `("", "")`."""
    runs = gate_evidence.default_branch_runs(gh, base)
    if not runs:
        return "", ""
    for run in runs:
        conclusion = str(run.get("conclusion", "")).lower()
        if str(run.get("status", "")) != "completed" or conclusion in gate_evidence.NO_VERDICT:
            continue
        sha = str(run.get("headSha", ""))
        return (sha, "") if conclusion == "success" else ("", f"PR Gate is red at {sha[:9]}")
    return "", "no PR Gate run has judged the branch yet"


def is_ancestor(git: Git, older: str, newer: str) -> bool:
    return older == newer or _ok(git("merge-base", "--is-ancestor", older, newer))


def oldest(git: Git, shas: list[str]) -> tuple[str, str]:
    """`(the one of `shas` every other descends from, why there is none)`."""
    found = shas[0]
    for sha in shas[1:]:
        if is_ancestor(git, sha, found):
            found = sha
        elif not is_ancestor(git, found, sha):
            return "", f"the tiers judged diverging commits ({found[:9]}, {sha[:9]})"
    return found, ""


def green_target(project: str, git: Git, gh: Git, base: str, root: Path) -> tuple[str, str]:
    """`(the newest commit every tier has passed at or past, why QA waits)`."""
    shas, why = tier_shas(project, root)
    if why:
        return "", why
    passed, why = gate_sha(gh, base)
    if why:
        return "", why
    shas += [passed] if passed else []
    if not shas:
        return "", "no test tier has judged the branch"
    return oldest(git, shas)


# --- 2. what merged ----------------------------------------------------------------------


def bookkeeping(pr: dict) -> str:
    """What kind of machine bookkeeping `pr` is, "" for a change QA validates."""
    title = str(pr.get("title", ""))
    head = str(pr.get("headRefName", ""))
    author = str((pr.get("author") or {}).get("login", ""))
    if title.startswith("Tidy:"):
        return "tidy"
    if title.startswith("Release v") or head.startswith("release/"):
        return "release"
    if title.startswith("Adopt devkit") or "devkit-upgrade" in head:
        return "adoption"
    if "dependabot" in author or head.startswith("dependabot/"):
        return "dependabot"
    return ""


def unseen(git: Git, since: str, target: str) -> bool:
    """Whether everything changed after `since` up to `target` is tests, acceptance checks
    or prose, which no use of the project shows. 20 of the 69 PRs QA merged in the week
    of 2026-12-22 were only that, and each was QA'd in turn. Unreadable is not unseen."""
    changed = git("diff", "--name-only", f"{since}..{target}")
    paths = _out(changed).splitlines() if _ok(changed) else []
    return bool(paths) and all(UNSEEN.search(path) for path in paths)


def _gh_json(done: object) -> object:
    try:
        return json.loads(_out(done)) if _ok(done) else None
    except ValueError:
        return None


def merged_prs(git: Git, gh: Git, since: str, target: str) -> list[dict]:
    """Each PR squash-merged after `since` up to `target`, oldest first, read off GitHub;
    one it cannot read keeps the commit's subject. A commit with no `(#N)` was no PR."""
    log = git("log", "--first-parent", "--format=%H%x09%s", f"{since}..{target}")
    found = []
    for line in reversed(_out(log).splitlines()):
        sha, _, subject = line.partition("\t")
        match = SUBJECT_PR.search(subject)
        if not match:
            continue
        read = _gh_json(gh("pr", "view", match.group(1), "--json", PR_FIELDS))
        pr = read if isinstance(read, dict) else {"number": int(match.group(1)), "title": subject}
        found.append({**pr, "sha": sha, "bookkeeping": bookkeeping(pr)})
    return found


def fix_merged(state: State, prs: list[dict]) -> bool:
    """Whether a failed batch's fix is in `prs`, every PR up to the green commit. The fix is
    a PR from the failing session's own branch, or one whose `Follows:` line names a PR of
    the batch. Any newer commit once counted: social-scraper's second round was spent on a
    devkit adoption while the fix was unshipped (90ab81b3)."""
    batch = {pr.get("number") for pr in state.prs}
    for pr in prs:
        if pr.get("number") in batch:
            continue
        follows = {int(number) for number in FOLLOWS.findall(str(pr.get("body") or ""))}
        if (state.fix_branch and pr.get("headRefName") == state.fix_branch) or follows & batch:
            return True
    return False


def fix_awaited(state: State, now: _dt.datetime) -> bool:
    """Whether a fix that has not merged is still worth waiting for: the batch is `FIXING`,
    its branch is known, and `FIX_DEADLINE` has not passed."""
    sent = _time(state.dispatched)
    if state.status != FIXING or not state.fix_branch or sent is None:
        return False
    return now - sent < FIX_DEADLINE


# --- 3. the QA session ---------------------------------------------------------------------


def _since_failed(state: State) -> str:
    """What the brief of a later round says became of the last one's fix."""
    if state.why == NO_VERDICT:
        return "Whether that session fixed anything is not known."
    if state.fix_branch:
        return (
            f"No PR from its branch {state.fix_branch} is known to have merged, so its fix may "
            "have landed elsewhere or not at all: look for it before you write another."
        )
    return "A fix has merged and passed every tier since."


def owner_rule(python: str, root: Path = REPO_ROOT) -> str:
    """The brief's paragraph on not disturbing the owner (dd1fdc5a)."""
    left = "whatever they would prove, and defer what they left unproven as step 5 says."
    return f"   {owner_presence.rule(python, left, root)}"


def brief(project: str, target: str, prs: list[dict], state: State, root: Path = REPO_ROOT) -> str:
    """Everything a QA session is told: what merged and what each PR said it would do."""
    python = sweep.console_python()
    tool = root / "scripts" / "robo_qa.py"
    changes = "\n\n".join(
        f"### #{pr.get('number')} {pr.get('title', '')}\n{pr.get('url', '')}\n\n"
        f"{str(pr.get('body') or '(no description)').strip()[:BODY_LIMIT]}"
        for pr in prs
    )
    again = (
        f"\nThis is round {state.round + 1} of {MAX_ROUNDS}. The last QA of this batch "
        f"failed: {state.why}\n{_since_failed(state)} Judge the batch afresh; what merged "
        "since is among the changes below.\n"
        if state.round
        else ""
    )
    return f"""You are a robo QA session, dispatched by devkit. Read .claude/fixer.md first if
this checkout has it: it governs you as it governs a fixer, tests and provisioning
included. Every test tier has passed for the changes below, merged into {project} up to
{target[:12]}. Tests check what the code says. Your job is what a QA does: check that
each change does what it promised, for the person who uses this project, on this
machine, for real.
{again}
{changes}

1. From each description, and from any checks/*.toml it added or changed, work out the
   behaviour it promises. Read code only to find where and how to exercise it, never to
   decide what is expected.
2. Exercise it for real: run what is installed on this machine (the deploy has run),
   use the feature as its user would, read its real output, and measure on real content
   (the owner's real data, recordings or programs), never on a stand-in such as a test
   tone, a mock or a unit test. A change with no behaviour a user could see (a refactor,
   docs, tests) passes once you have confirmed that, saying so.
   The suites passed with these changes in, so do not run a whole suite or an end-to-end
   tier again, a runtime or dependency move included: it says nothing new and is filed as
   friction. Where a promise is itself a test, run that test file alone.
{owner_rule(python, root)}
   What shows within minutes (a dashboard's next refresh, a job's next fire) you wait for in one Bash call
   with run_in_background, an until loop ending `|| [ $SECONDS -gt 900 ]`, then end
   your turn: its notice wakes you. A command already running in the background wakes
   you the same way when it exits, so never poll its output file. To go on at a file
   your own background command writes as it runs, background that until loop too, or
   put it in `Monitor`, and end your turn.
   Wait never in a foreground loop or a sleep, which holds the turn and is filed as
   friction.
3. If every change does what it promised, record:
   "{python}" "{tool}" verdict {project} pass --why "<what you exercised and saw, per PR>"
   then write logs/ship-intent.md with nothing changed in this tree, its body saying QA
   passed, so the pass reads this session as finished (.claude/ship-intent.md).
4. If any does not, record first:
   "{python}" "{tool}" verdict {project} fail --why "<per PR: expected, then what you saw, with numbers>"
   Then fix it in this tree as a fixer would. Write checks/<id>.toml for the failed
   expectation first (.claude/rules/local-e2e.md), then the fix and the test that would
   have caught it, then logs/ship-intent.md, its body ending with a Follows: #N line
   for each PR that failed. Your fix goes through every test tier and
   then to a new QA session; your judgement of your own fix does not count.
   A promise no setting of an outside tool can keep is a choice, and yours, not a blocker
   and not the owner's: show that none keeps it, then ship what comes closest. Where the
   promise is the PR author's wording, correct it wherever it stands, a check's request
   and bound included, and say in the intent what is given up. The owner's own words you
   never reword.
   Fail and fix only what the person who uses {project} would notice. A flaw in a test, in
   the wording of a check or in a description is none: name it in the verdict and leave it,
   and never write a check that measures another check.
5. If nothing failed but a promise can only show over time (a scheduled job's next
   run, logs that build up through the owner's use, a day of real data), or only by
   disturbing an owner step 2's wait found at the PC, defer it rather than guess.
   Write checks/<id>.toml that measures that promise on real data
   (.claude/rules/local-e2e.md: `case` for what only the owner's use brings about;
   leave `on` unset or name this PC), with a new <id>. Then logs/ship-intent.md, its
   body saying QA deferred to that check, then record:
   "{python}" "{tool}" verdict {project} defer --check <id> --why "<per PR: what you saw now, and what the check waits for>"
   (--check once per check). The health run measures each check from then on; all of
   them passing passes the batch, and one that fails twice fails it.

"Could not verify" and "should work" are fails. Defer only for evidence that does not
exist yet: a change you could have exercised now, with nobody at the PC to disturb, and
did not is a fail. Record a
verdict before anything else ends the session.
"""


def open_session(project: str, checkout: Path, base: str, prompt: str) -> tuple[int, str, str]:
    """A background session in a tree cut for it off `origin/<base>`: `(code, tree, said)`.
    A refused launch leaves no tree and no branch behind, as `after-merge-pass` does."""
    if agent_tabs.is_elevated():
        return 1, "", agent_tabs.ELEVATED
    # Answered as the fix pass answers it for a fixer (`fix_loop.judge_machine_death`): on
    # alex-pc, 2026-12-19, personal-website's QA died on "Workspace not trusted" every fire,
    # each in a fresh tree, while nothing here ever trusted the checkout above them.
    if not fix_reports.trust(checkout):
        return 1, "", f"Claude Code does not trust {checkout}, and it could not be answered"
    name = tb.branch_name(tb.slugify(f"qa {project}"), set())
    tree, branch = fix_trees.cut_fresh_tree(checkout, name, base)
    if tree is None:
        return 1, "", f"could not cut {branch} off origin/{base}"
    for note in fix_trees.provision_tree(tree):
        print(f"  {note}")
    key = f"qa:{project}"
    fix_reports.stamp(tree, key, f"robo QA of {project}", problem=key)
    (tree / fix_reports.ORIGIN_FILE).write_text("fix-pass\n", encoding="utf-8")
    launch = agent_models.Launch("claude-bg")
    code = fix_send.fix_prs.open_session(launch, tree, branch, prompt, f"{project} robo QA")
    if code != 0:
        git = sweep.git_for(checkout)
        git("worktree", "remove", "--force", str(tree))
        git("branch", "-D", branch)
        return code, "", f"the session launch exited {code}"
    return 0, str(tree), ""


def _notify(title: str, message: str) -> object:
    # Shown, not pushed. The report itself already colours the page (`qa_state.view`).
    return notices.record("robo-qa", title, message)


@dataclass(frozen=True)
class Seams:
    """What `tend` reaches outside itself."""

    root: Path = REPO_ROOT
    git_for: Callable[[Path], Git] = sweep.git_for
    gh_for: Callable[[Path], Git] = sweep.gh_for
    launch: Launch = open_session
    notify: Notify = _notify
    now: Callable[[], _dt.datetime] = field(default=_dt.datetime.now)
    # Read off the devkit checkout's ledger, so a test's is never the live one.
    login_refused: Callable[[Path], bool] = fix_loop.login_refused_here


# --- 4 and 5. reading back, and reporting -------------------------------------------------


def report(project: str, state: State, why: str, seams: Seams) -> State:
    """A report on the dashboard, and a notice there, once per `why`."""
    if any(r.get("why") == why and r.get("target") == state.target for r in state.reports):
        return state
    numbers = ", ".join(f"#{pr.get('number')}" for pr in state.prs) or "no PRs"
    entry = {"at": _stamp(seams.now()), "target": state.target, "prs": state.prs, "why": why}
    seams.notify(f"{project}: robo QA found a problem ({numbers})", why[:600])
    return replace(state, reports=[*state.reports, entry])


def _round(state: State, result: str, why: str, now: _dt.datetime) -> State:
    entry = {
        "at": _stamp(now),
        "target": state.target,
        "round": state.round + 1,
        "result": result,
        "prs": [pr.get("number") for pr in state.prs],
        "why": why,
    }
    return replace(state, history=[*state.history, entry])


def fix_branch(tree: str, seams: Seams) -> str:
    """The branch the session in `tree` ships from, "" where it cannot be read. A tree that
    lost its `.git` answers for the checkout above it, so only a task branch is believed."""
    said = _out(seams.git_for(Path(tree))("branch", "--show-current")) if tree else ""
    return said if said.startswith(tb.BRANCH_PREFIX) else ""


def conclude(project: str, state: State, seams: Seams) -> tuple[State, str]:
    """Read back the QA session out on `state`: `(state, the line to print)`."""
    verdict = qa_state.read_verdict(project, seams.root)
    now = seams.now()
    when, sent = _time(str(verdict.get("at", ""))), _time(state.dispatched)
    fresh = when is not None and sent is not None and when >= sent
    if fresh and verdict.get("target") == state.target:
        result, why = str(verdict.get("result", "")), str(verdict.get("why", ""))
    elif sent is not None and now - sent >= QA_DEADLINE:
        result, why = FAIL, NO_VERDICT
    else:
        return state, f"{project}: QA of {state.target[:9]} in progress"
    checks = [str(c) for c in verdict.get("checks", [])] if result == DEFER else []
    if result == DEFER and not checks:
        result, why = FAIL, f"the QA session deferred to no check: {why}"
    state = _round(state, result, why, now)
    if result == DEFER:
        entry: dict[str, object] = {"target": state.target, "prs": state.prs, "checks": checks}
        entry |= {"since": _stamp(now), "why": why, "round": state.round + 1}
        state = replace(state, deferred=[*state.deferred, entry])
        state = replace(state, qa_through=state.target, status=IDLE, round=0, why="", tree="")
        return state, f"{project}: QA at {state.target[:9]} deferred to {', '.join(checks)}"
    if result == PASS:
        state = replace(state, qa_through=state.target, status=IDLE, round=0, why="", tree="")
        return state, f"{project}: QA passed at {state.target[:9]}"
    branch = "" if why == NO_VERDICT else fix_branch(state.tree, seams)
    state = replace(state, round=state.round + 1, why=why, tree="", fix_branch=branch)
    if state.round >= MAX_ROUNDS:
        state = report(project, state, f"QA failed {state.round} rounds: {why}", seams)
        state = replace(state, qa_through=state.target, status=IDLE, round=0)
        return state, f"{project}: QA failed {MAX_ROUNDS} rounds; reported"
    state = replace(state, status=FIXING)
    return state, f"{project}: QA failed at {state.target[:9]}; its fix goes through the tiers"


def check_outcome(project: str, ident: str, since: _dt.datetime, seams: Seams) -> tuple[str, str]:
    """`(PASS, FAIL or "" for not yet, why)` for one deferred check, read off
    `acceptance.py`'s state on this machine."""
    where = acceptance.check_dir(project, ident, seams.root) / acceptance.STATE_FILE
    if not where.is_file():
        if seams.now() - since >= DEFER_ARRIVAL:
            days = DEFER_ARRIVAL.days
            return FAIL, f"checks/{ident}.toml never reached this PC's health run in {days} days"
        return "", f"{ident} not on origin yet"
    found = acceptance.load_state(project, ident, seams.root)
    if found.status == acceptance.PASSED:
        return PASS, f"{ident} passed"
    if found.status == acceptance.REPORTED:
        return FAIL, f"checks/{ident}.toml failed {acceptance.MAX_FAILS} times: {found.why}"
    return "", f"{ident} {found.status}"


def settle(project: str, state: State, seams: Seams) -> tuple[State, list[str]]:
    """Judge each deferred batch whose checks have all said: `(state, lines to print)`.
    A batch still waiting stays, unless it is past `DEFER_DEADLINE`."""
    kept, lines, now = [], [], seams.now()
    for entry in state.deferred:
        since = _time(str(entry.get("since", ""))) or now
        said = [check_outcome(project, ident, since, seams) for ident in entry.get("checks", [])]
        failed = [why for result, why in said if result == FAIL]
        waiting = [why for result, why in said if not result]
        if waiting and not failed:
            if now - since < DEFER_DEADLINE:
                kept.append(entry)
                continue
            failed = [f"no verdict in {DEFER_DEADLINE.days} days ({'; '.join(waiting)})"]
        # The batch as its own state, so `report` and `_round` name its commit and PRs.
        batch = replace(
            state,
            target=str(entry.get("target", "")),
            prs=entry.get("prs", []),
            round=max(int(entry.get("round", 1)) - 1, 0),
        )
        if failed:
            why = f"deferred QA failed: {'; '.join(failed)}"
            batch = _round(report(project, batch, why, seams), FAIL, why, now)
            lines.append(f"{project}: deferred QA of {batch.target[:9]} failed; reported")
        else:
            batch = _round(batch, PASS, "; ".join(why for _, why in said), now)
            lines.append(f"{project}: deferred QA of {batch.target[:9]} passed")
        state = replace(state, history=batch.history, reports=batch.reports)
    return replace(state, deferred=kept), lines


def tend(project: str, checkout: Path, seams: Seams) -> tuple[State, str]:
    """Move one project's QA on by one fire: `(its state, the line to print)`. Deferred
    batches are settled first, whatever the rest of the fire finds."""
    before, notes = settle(project, qa_state.load(project, seams.root), seams)
    state, line = _tend(project, checkout, before, seams)
    return hold_checks(project, before, state, seams), "; ".join([*notes, line])


# --- the checks a QA session holds -----------------------------------------------------------


def changed_checks(git: Git, since: str, target: str) -> tuple[str, ...]:
    """The id of each acceptance check changed after `since` up to `target`, and still there."""
    where = f"{acceptance.CHECKS_DIR}/"
    changed = git("diff", "--name-only", "--diff-filter=d", f"{since}..{target}", "--", where)
    paths = [Path(line) for line in _out(changed).splitlines()] if _ok(changed) else []
    return tuple(p.stem for p in paths if p.suffix == ".toml" and acceptance.ID.match(p.stem))


def qa_holder() -> str:
    """Who a QA's claims say holds them. Not the bare host, whose own fix pass would read
    the claim as its own and send a fixer all the same."""
    return f"robo-qa@{job_claims.harness_events.host_name()}"


def take_checks(
    project: str, idents: Iterable[str], seams: Seams
) -> tuple[list[str], dict[str, str]]:
    """Claim the work on each check: `(the ones this QA holds, id -> who has another)`.

    A check a QA is out on is one it will fix if it fails, and the fix pass sends a fixer
    at the same check once it is reported: #1393 and most of a fixer's session were one
    fix, on two PCs (63dde3f6). A claim that could not be made counts as held, as the fix
    pass's do: the next fire asks again, and QA goes on meanwhile.
    """
    held, theirs = [], {}
    git = seams.git_for(seams.root)
    for ident in idents:
        with sweep.until(time.monotonic() + job_claims.PUSH_SECONDS):
            attempt = job_claims.claim(
                git, fix_checks.claim_of(project, ident), job_claims.HARNESS, qa_holder()
            )
        if attempt.outcome == job_claims.LOST:
            theirs[ident] = attempt.holder or "another PC"
        else:
            held.append(ident)
    return held, theirs


def hold_checks(project: str, before: State, state: State, seams: Seams) -> State:
    """Keep `state`'s claims while its QA or that QA's fix is out, restamped on every fire
    after the one that took them, since a fix is waited for past a claim's TTL; give back
    the rest, so a check QA leaves still failing gets its fixer."""
    out = state.status == QA or fix_awaited(state, seams.now())
    kept = state.checks if out else []
    for ident in dict.fromkeys([*before.checks, *state.checks]):
        if ident not in kept:
            with sweep.until(time.monotonic() + job_claims.PUSH_SECONDS):
                job_claims.release(
                    seams.git_for(seams.root), fix_checks.claim_of(project, ident), qa_holder()
                )
    if kept and state.dispatched == before.dispatched:
        kept, _ = take_checks(project, kept, seams)
    return replace(state, checks=kept)


def leave_to_fixers(theirs: dict[str, str]) -> str:
    """What the brief adds when a fixer was already sent at a check of the batch."""
    if not theirs:
        return ""
    named = ", ".join(f"checks/{ident}.toml ({who})" for ident, who in theirs.items())
    return (
        f"\nA fixer was sent in the last hours at: {named}. Judge the change all the same, but "
        "before you fix such a check or what it measures, fetch origin and look for that "
        "fixer's commit or open PR: build on what merged, and leave to it what is still open.\n"
    )


def _tend(project: str, checkout: Path, state: State, seams: Seams) -> tuple[State, str]:
    git, gh = seams.git_for(checkout), seams.gh_for(checkout)
    if not _ok(git("fetch", "--quiet", "origin")):
        return state, f"{project}: origin unread"
    base = tb.detect_default_branch(git, fallback="main")
    tip = _out(git("rev-parse", f"origin/{base}"))
    if not tip:
        return state, f"{project}: no origin/{base}"
    if not state.qa_through:
        # QA starts from now: what merged before it was never promised a QA.
        return replace(state, qa_through=tip), f"{project}: QA starts at {tip[:9]}"
    if state.status == QA:
        return conclude(project, state, seams)
    target, why = green_target(project, git, gh, base, seams.root)
    if not target:
        return state, f"{project}: QA waits: {why}"
    after = state.target if state.status == FIXING else state.qa_through
    if target == after or not is_ancestor(git, after, target):
        waiting = "its fix" if state.status == FIXING else "a change"
        return state, f"{project}: QA waits for {waiting} to pass every tier"
    prs = merged_prs(git, gh, state.qa_through, target)
    if fix_merged(state, prs):
        state = replace(state, fix_branch="")
    if fix_awaited(state, seams.now()):
        return state, f"{project}: QA waits for its fix ({state.fix_branch}) to merge"
    real = [pr for pr in prs if not pr["bookkeeping"]]
    if nothing := _nothing_to_qa(git, real, state.qa_through, target):
        state = replace(state, qa_through=target, status=IDLE, round=0, why="")
        return state, f"{project}: {nothing} merged; QA'd through {target[:9]}"
    checks = changed_checks(git, state.qa_through, target)
    return dispatch(project, checkout, base, Batch(target, real, checks), state, seams)


def _nothing_to_qa(git: Git, real: list[dict], since: str, target: str) -> str:
    """What the batch is only made of when it is QA'd by moving on, or ""."""
    if not real:
        return "only bookkeeping"
    return "nothing a user could see" if unseen(git, since, target) else ""


def _qad_today(state: State, now: _dt.datetime) -> bool:
    last = _time(state.dispatched)
    return last is not None and now - last < QA_EVERY


@dataclass(frozen=True)
class Batch:
    """What one QA session judges: the green commit, the PRs merged up to it, and the
    acceptance checks they changed."""

    target: str
    prs: list[dict]
    checks: tuple[str, ...] = ()


def dispatch(
    project: str, checkout: Path, base: str, batch: Batch, state: State, seams: Seams
) -> tuple[State, str]:
    """Send a QA session at `batch`: `(state, the line to print)`. A launch refused is
    reported, and the batch stays un-QA'd for the next fire to send again. A refused
    login holds it unreported: that row already awaits the person, and a session sent
    into it would fail its round by saying nothing."""
    if _qad_today(state, seams.now()):
        return state, f"{project}: QA waits: one a day, and the last went at {state.dispatched}"
    if seams.login_refused(seams.root):
        return state, f"{project}: QA waits: this machine's Claude Code login is refused"
    if why := session_budget.over(seams.root, session_budget.QA):
        return state, f"{project}: QA waits: {why}"
    target, prs, before = batch.target, batch.prs, state
    state = replace(state, target=target, prs=[_summary(pr) for pr in prs])
    # Before the launch, so no fixer is sent at one of them while the session opens. A
    # launch refused leaves them on a state that is not out, and `hold_checks` gives them back.
    held, theirs = take_checks(project, batch.checks, seams)
    state = replace(state, checks=held)
    prompt = brief(project, target, prs, state, seams.root) + leave_to_fixers(theirs)
    qa_state.project_dir(project, seams.root).joinpath(qa_state.VERDICT_FILE).unlink(
        missing_ok=True
    )
    code, tree, said = seams.launch(project, checkout, base, prompt)
    if code != 0:
        state = report(project, state, f"the QA session could not start: {said}", seams)
        # The commit it waits past stays the failed one: moved to `target`, a failed
        # batch's next fire would wait for a commit newer than its own fix.
        if before.status == FIXING:
            state = replace(state, target=before.target, prs=before.prs)
        return state, f"{project}: QA not started -- {said}"
    session_budget.record(seams.root, session_budget.QA, project)
    state = replace(state, status=QA, dispatched=_stamp(seams.now()), tree=tree)
    numbers = ", ".join(f"#{pr['number']}" for pr in state.prs)
    return state, f"{project}: QA sent at {target[:9]} for {numbers}"


def _summary(pr: dict) -> dict:
    return {key: pr.get(key) for key in ("number", "title", "url", "sha")}


def dispatches_here(root: Path) -> bool:
    """Whether this machine spends sessions: `devkit.fixPass` is `dispatch`."""
    try:
        return project_registry.setting("devkit.fixPass", "off", repo_root=root) == DISPATCH
    except project_registry.RegistryError:
        return False


def tend_all(checkouts: Path, names: Iterable[str], seams: Seams) -> list[str]:
    """Every project in `names` whose checkout is here, tended; the lines printed."""
    if not dispatches_here(seams.root):
        print("robo QA: devkit.fixPass is not dispatch on this machine; no QA sent", flush=True)
        return []
    lines = []
    for name in names:
        checkout = checkouts / name
        if name in NOT_QAD or not checkout.is_dir():
            continue
        try:
            state, line = tend(name, checkout, seams)
        except OSError as exc:  # one project's broken checkout must not stop the rest
            line = f"{name}: QA could not be tended -- {exc}"
        else:
            qa_state.save(name, state, seams.root)
        print(f"qa {line}", flush=True)
        lines.append(line)
    return lines


# --- the CLI -----------------------------------------------------------------------------------


def check_refusal(
    project: str, result: str, checks: list[str], tree: str, root: Path = acceptance.REPO_ROOT
) -> str:
    """Why `checks` cannot go with a `result` verdict, "" when they can.

    A defer names at least one check, each a valid id, written in the QA's tree when the
    tree is known, and new to this PC: a check that already has a state here would
    settle the batch on a verdict given before it existed.
    """
    if result != DEFER:
        return f"--check goes with defer, not {result}" if checks else ""
    if not checks:
        return "defer needs --check <id>, the acceptance check that will judge it"
    for ident in checks:
        if not acceptance.ID.match(ident):
            return f"{ident!r} is not a check id (lowercase letters, digits and dashes)"
        if tree and not (Path(tree) / acceptance.CHECKS_DIR / f"{ident}.toml").is_file():
            return f"no {acceptance.CHECKS_DIR}/{ident}.toml in {tree}: write it first"
        if (acceptance.check_dir(project, ident, root) / acceptance.STATE_FILE).is_file():
            return f"checks/{ident}.toml already has a verdict on this PC: give the check a new id"
    return ""


def cmd_verdict(args: argparse.Namespace) -> int:
    state = qa_state.load(args.project)
    if state.status != QA:
        print(f"robo QA: no QA of {args.project} is out", file=sys.stderr)
        return 2
    if not args.why.strip():
        print("robo QA: --why is required", file=sys.stderr)
        return 2
    checks = list(dict.fromkeys(args.check or []))
    refused = check_refusal(args.project, args.result, checks, state.tree)
    if refused:
        print(f"robo QA: {refused}", file=sys.stderr)
        return 2
    verdict = {
        "result": args.result,
        "why": args.why.strip(),
        "target": state.target,
        "at": _stamp(_dt.datetime.now()),
    }
    if checks:
        verdict["checks"] = checks
    qa_state.write_verdict(args.project, verdict)
    print(f"{args.project}: QA {args.result} recorded for {state.target[:12]}")
    return 0


def cmd_list(_args: argparse.Namespace) -> int:
    seen = qa_state.view()
    for row in seen["projects"]:
        print(f"{row['project']}: {row['status']} (QA'd through {row['qa_through']}) {row['why']}")
        for entry in row.get("deferred", []):
            numbers = ", ".join(f"#{n}" for n in entry["prs"])
            print(f"  deferred {entry['target']} ({numbers}) to {', '.join(entry['checks'])}")
    for item in seen["reports"]:
        print(f"REPORT {item['project']} {item['at']}: {item['why']}")
    return 0


def cmd_dismiss(args: argparse.Namespace) -> int:
    state = qa_state.load(args.project)
    qa_state.save(args.project, replace(state, reports=[]))
    print(f"{args.project}: {len(state.reports)} report(s) dismissed")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    verdict = sub.add_parser("verdict", help="the QA session records what it found")
    verdict.add_argument("project")
    verdict.add_argument("result", choices=(PASS, FAIL, DEFER))
    verdict.add_argument("--why", required=True)
    verdict.add_argument(
        "--check",
        action="append",
        metavar="ID",
        help="with defer: the checks/<id>.toml whose acceptance verdict judges the batch",
    )
    sub.add_parser("list", help="every project's QA, and the open reports")
    dismiss = sub.add_parser("dismiss", help="clear a project's reports from the dashboard")
    dismiss.add_argument("project")
    return parser


COMMANDS = {"verdict": cmd_verdict, "list": cmd_list, "dismiss": cmd_dismiss}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return COMMANDS[args.command](args)


if __name__ == "__main__":
    utf8_console.pin()
    sys.exit(main())
