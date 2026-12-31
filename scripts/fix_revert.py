#!/usr/bin/env python3
"""Fix or revert: a direct-flow default branch that stayed red gets its bad commits taken off.

A project in the direct flow (`delivery.py`) merges first, so a bad commit reaches its
default branch and a fixer goes after it there. If that fixer has not turned it green
within `RED_GRACE` of the first pass that saw the red (`red_seen.py`, never the commit's own
time: a PC that slept through the hours must not spend the fixer's chance in its first
pass), the branch stops waiting: every project session is cutting from a red tip, every
merge on it lands one more red, and devkit's own release waits for a green commit. So the
commits that made it red are reverted, each through the same road as any other change,
and each revert carries a queue task to land the work again with the failure fixed, so
nothing is lost with it.

**A fixer still at the red holds it** (`fix_ledger.fixer_at_branch`), past the grace to
`RED_CEILING` and no further: reverting under a fixer about to land would only queue the
same work twice. The fix trigger starts a pass once either mark is reached
(`red_seen.lapsed`), so the grace is not stretched by the half-hourly backstop.

**The red range** (`red_range`) is the commits of the default branch after `origin/green`
up to the oldest one that failed the way the tip fails: its failing jobs, read per commit,
overlap the tip's (`failed_jobs`). A gate that ran on that commit saw every commit since
the last green one, and any of them may be the cause. Only a run whose conclusion is
`failure` and whose job really ran counts as red; a commit that failed on other jobs is
not this red; a commit the gate passed ends the range below it, in case `green` is lagging.
When nothing in the range matches, nothing is reverted, and it stays the fixer's.

**What is never named** (`candidates`): tidy's own commit, known by its exact subject and
author, so a session's `Tidy: drop the helper` is not exempt; a release, whose red is a
missing tag and whose revert would leave the real cause on the branch; and a `Revert "`
commit, which is this module's, and reverting it would land the very work it took off.
Nor a commit that touched only after-merge task files (`queue_only`): no gate runs them,
and reverting a cleanup brings finished tasks back.

**A job never green is no commit's red** (`ever_green`): a tip job that passed in none of
the newest passed runs has been red since it was added, so the range is read without it,
and a red made only of such jobs reverts nothing and stays the fixer's.

**Each revert is an intent in a disposable tree**, as `fix_drift.py` carries a relock:
`agent/revert-<sha7>` off `origin/<base>`, `git revert` staged, the queue file beside it,
and the ship task commits, pushes and labels it `merge-now` like anything else in the flow.
A tidy commit after the target that touches a file the target touched goes in the same
revert, newest first (`tidied_after`): it reformatted those very lines, so without it the
revert conflicts in the ordinary case. The next post-merge tidy formats again.

**One revert per sha, ever.** A branch already there says so, on origin or here, where
the intent may still be waiting for the ship task. A merged PR says so too: merging can
delete the branch, and a second revert of a commit already gone would only conflict.
Across PCs it is a claim (`revert_claim`, `job_claims.REVERT`) taken before the tree is
cut, and failing closed: the branch is not on origin until the ship task pushes it, so two
PCs at one red each cut their own. tvshell's 419e85f was reverted by both within a second;
the twins' re-land prompts differed by the minutes each had waited, one merged as #75,
and the other's push was refused on the retired name on every pass after (3942938c).

**The re-land cycle ends at one.** The queue task asks for a `Reland-of: <sha>` trailer. A
commit carrying one that goes red is reverted once more, with nothing queued, and filed
for the devkit session: work that has failed twice needs more than a third try.

**Never in a gated project**, and never on evidence that does not implicate a commit
(`revertible`): a run no runner took, a bill, a release commit's red by construction, or
what tidy still owns. A commit the revert conflicts on is left alone, said in the record
and tried again by a later pass: forcing one takes later work down with it. It is **not**
filed: the branch's fixer is still on the red, which escalates through the fixer ledger
if it stays, and a finding would only send the devkit session at a project's red -- and,
since each pass tries again, be filed again after every resolve while the conflict lasts.

Tested in `tests/test_fix_revert.py`.
"""

from __future__ import annotations

import datetime as _dt
import json
import re
import sys
from dataclasses import dataclass, replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import delivery
import fix_cycle
import fix_findings
import fix_ledger
import fix_loop
import fix_plan
import fix_reports
import fix_trees
import gate_evidence
import job_claims
import red_seen
import ship_intent
import sweep

# How long a default branch may stay red, from when a pass first saw it, before the commits
# are reverted; and how long a fixer still at it may hold that. Both live in `red_seen`,
# which says why each is what it is, because the fix trigger reads them too.
RED_GRACE = red_seen.REVERT_GRACE
RED_CEILING = red_seen.REVERT_CEILING

# The branch the post-merge job fast-forwards to each commit whose gate passed. Missing means
# no commit has been judged green yet: with no floor there is no range, so nothing is reverted.
GREEN_REF = "refs/remotes/origin/green"
# Named by `delivery`, which exempts these branches from waiting for CI.
BRANCH_PREFIX = delivery.REVERT_PREFIX
QUEUE_DIR = Path(".devkit-queue")
# The post-merge job's commit, exactly: `tidy-main.py`'s subject and author.
TIDY_SUBJECT = "Tidy: formatters, baselines and mirrors"
TIDY_AUTHOR = "github-actions[bot]"
# Subjects that are never the cause: this module's own, and a release's.
REVERT_SUBJECT = 'Revert "'
RELEASE_SUBJECT = re.compile(r"Release v\d+\.\d+\.\d+\b")
# The line a re-land's commit carries (`reland_task`), which ends the cycle at one.
RELAND_TRAILER = re.compile(r"^Reland-of:\s*(\S+)\s*$", re.M)
# What `git revert` prints for each path whose content it could not apply. Other kinds
# (modify/delete) word their lines differently and are not named.
CONFLICT_PATH = re.compile(r"^CONFLICT \([^)]*\): Merge conflict in (\S+)\s*$", re.M)
# Runs read to place the first red commit: past `RED_GRACE` at a busy project's rate.
RUN_WINDOW = 100
# Passed runs read for the jobs that have been green (`ever_green`): one may skip a job,
# as PR Gate's E2E runs only for the newest commit of a burst.
GREEN_RUNS_READ = 5
# More commits than this in one range is not a bad commit: something is wrong with `green`,
# and a mass revert would be the larger incident. Filed instead.
MOST_REVERTS = 10
# One commit per `%x1e`, its fields split by `%x1f`: the body runs over many lines, and a
# subject may hold anything but a control character.
LOG_FORMAT = "%H%x1f%P%x1f%ct%x1f%an%x1f%s%x1f%B%x1e"


@dataclass(frozen=True)
class Commit:
    sha: str
    subject: str
    when: float  # the commit time, which for a squash is when its PR merged
    merge: bool = False  # two parents: reverted against the first
    author: str = ""
    reland_of: str = ""  # what its `Reland-of:` trailer names
    red_before: frozenset[str] = frozenset()  # failure ids already red on an older commit

    @property
    def short(self) -> str:
        return self.sha[:7]

    @property
    def branch(self) -> str:
        return f"{BRANCH_PREFIX}{self.short}"

    @property
    def task(self) -> Path:
        return QUEUE_DIR / f"reland-{self.short}.toml"

    @property
    def is_tidy(self) -> bool:
        return self.subject == TIDY_SUBJECT and self.author == TIDY_AUTHOR

    @property
    def is_release(self) -> bool:
        return RELEASE_SUBJECT.match(self.subject) is not None


def parse_log(text: str) -> list[Commit]:
    """`LOG_FORMAT` records as commits; one that is not a commit is left out."""
    commits = []
    for record in str(text).split("\x1e"):
        fields = record.strip("\r\n").split("\x1f", 5)  # a bare `strip` eats `\x1f` too
        if len(fields) != 6 or not fields[0] or not fields[2].isdigit():
            continue
        sha, parents, when, author, subject, body = fields
        trailer = RELAND_TRAILER.search(body)
        relands = trailer.group(1) if trailer else ""
        merge = len(parents.split()) > 1
        commits.append(Commit(sha, subject, float(when), merge, author, relands))
    return commits


def judged_runs(runs: list[dict]) -> dict[str, tuple[bool, str]]:
    """Commit -> `(passed, run id)`, newest judging run first as `gh` lists them. Only
    `success` and `failure` judge: a run that was cancelled, timed out or never started
    said nothing about the commit."""
    judged: dict[str, tuple[bool, str]] = {}
    for run in runs:
        sha = str(run.get("headSha", ""))
        conclusion = str(run.get("conclusion", "")).lower()
        finished = str(run.get("status", "")) == "completed"
        if sha and finished and conclusion in ("success", "failure"):
            judged.setdefault(sha, (conclusion == "success", str(run.get("databaseId", ""))))
    return judged


def failed_jobs(jobs: list[dict]) -> frozenset[str]:
    """The names of the jobs that failed on something the repo did: a job GitHub refused
    or never gave a runner ran no step, and one red only in a `fix_plan.is_runner_step`
    failed to be stood up or fetched. Empty for a run with no such job, which says nothing
    about its commit."""
    names = set()
    for job in jobs:
        if str(job.get("conclusion", "")).lower() != "failure":
            continue
        steps = [step for step in job.get("steps", []) or [] if isinstance(step, dict)]
        red = [s for s in steps if str(s.get("conclusion", "")).lower() == "failure"]
        if steps and not (red and all(fix_plan.is_runner_step(str(s.get("name"))) for s in red)):
            names.add(str(job.get("name", "?")))
    return frozenset(names)


def red_range(
    commits: list[Commit],
    verdicts: dict[str, frozenset[str]],
    tip_jobs: frozenset[str],
    named: dict[str, frozenset[str]] | None = None,
    tip_named: frozenset[str] = frozenset(),
) -> list[Commit]:
    """The commits that may have turned the branch red the way the tip is red, oldest first.

    `commits` start after `green`. `verdicts` maps a commit to its failing jobs, empty for
    one the gate passed; a commit it has no entry for was not judged. A judged commit whose
    failing jobs miss `tip_jobs` ran those jobs clean, so it and everything before it are
    cleared of this red. The range ends at the oldest commit since then that overlaps them,
    and a release never ends it: `[Release vX, Y]` red on one job is Y's. Empty when none does.

    A job already red hides what a later commit adds inside it, so `named` (a red commit's
    failing test ids and lint findings, `fix_plan.signature_from_logs`) widens the range to
    the commit each of `tip_named` first appears on: 7af7392e reverted the oldest red
    commit alone, and the tip's other failures, from commits after it, left main red.
    """
    start, first_red = 0, None
    for index, commit in enumerate(commits):
        jobs = verdicts.get(commit.sha)
        if jobs is None:
            continue
        if not jobs & tip_jobs:
            start, first_red = index + 1, None
        elif first_red is None and not commit.is_release:
            first_red = index
    if first_red is None:
        return []
    return commits[start : _first_named(commits, start, first_red, named or {}, tip_named) + 1]


def _first_named(
    commits: list[Commit],
    start: int,
    end: int,
    named: dict[str, frozenset[str]],
    tip_named: frozenset[str],
) -> int:
    """The newest of `end` and each commit from `start` where a tip entry first appears."""
    unplaced = set(tip_named)
    for index in range(start, len(commits)):
        found = unplaced & named.get(commits[index].sha, frozenset())
        if found and not commits[index].is_release:
            end, unplaced = max(end, index), unplaced - found
    return end


def overdue(seen: _dt.datetime, now: _dt.datetime, fixing: bool = False) -> bool:
    """Whether this red has waited long enough since a pass first saw it (`red_seen`):
    `RED_GRACE`, or `RED_CEILING` while a fixer is still at it."""
    return now - seen >= (RED_CEILING if fixing else RED_GRACE)


def _minutes(waited: _dt.timedelta) -> str:
    return f"{max(0, int(waited.total_seconds() // 60))} minutes"


def candidates(commits: list[Commit]) -> list[Commit]:
    """The commits in a range a revert may name: none of tidy's, a release or a revert."""
    return [
        commit
        for commit in commits
        if not (commit.is_tidy or commit.is_release or commit.subject.startswith(REVERT_SUBJECT))
    ]


def queue_only(paths: frozenset[str]) -> bool:
    """Whether a commit touched nothing but after-merge task files, which no gate runs: it
    cannot be a red's cause, and reverting it only brings finished tasks back. agent-
    terminal's f5e0fac deleted one task file and was reverted for an E2E red (5d5a12c1).
    Empty, git could not say, which is not the same."""
    return bool(paths) and all(p.split("/", 1)[0] == QUEUE_DIR.name for p in paths)


def green_jobs(jobs: list[dict]) -> frozenset[str]:
    """The names of the jobs of a run that concluded `success`."""
    return frozenset(
        str(job.get("name", "?"))
        for job in jobs
        if str(job.get("conclusion", "")).lower() == "success"
    )


def with_red_before(
    commits: list[Commit], chosen: list[Commit], named: dict[str, frozenset[str]]
) -> list[Commit]:
    """`chosen`, each carrying the failure ids `named` already holds for a commit older than
    it in `commits`. Those were red before it landed, so not its doing: agent-terminal's
    re-land of 894ba8c was told eight failures were in its files, and five failed on main
    after the revert too (69230cf4)."""
    seen: set[str] = set()
    before: dict[str, frozenset[str]] = {}
    for commit in commits:
        before[commit.sha] = frozenset(seen)
        seen |= named.get(commit.sha, frozenset())
    return [replace(c, red_before=before.get(c.sha, frozenset())) for c in chosen]


def revertible(failure: fix_plan.Failure) -> bool:
    """Whether this red says anything about a commit: a default branch's, read, naming a
    failure, and neither the runner's nor the bill's nor a release's nor, while its grace
    lasts, tidy's. Nor one under a tip whose gate is still running: the fix may be in it."""
    sig = failure.signature
    if failure.kind != fix_plan.BRANCH or failure.unread or failure.lost_runs:
        return False
    if failure.tip_running:
        return False
    if fix_plan.names_nothing(sig) or fix_plan.is_runner_side(sig):
        return False
    if fix_plan.is_billing_refused(sig) or fix_plan.is_release_red(sig):
        return False
    # A red the harness explains is held behind devkit's session (`fix_cycle.
    # harness_explains`), so its range grows with every merge until a release lands, and
    # no project commit in it is the cause: agent-terminal's 26-commit range, red on the
    # vendored `test_manifest_has_no_unknown_keys`, was filed `revert-range-long` four
    # times over (4de3ca5f) while the release that greened it was stuck.
    if any(fix_cycle.is_harness_entry(entry) for entry in sig):
        return False
    return failure.tidy_lapsed or not fix_plan.is_tidy_owned(sig, failure.hooks)


def _shown(signature: tuple[str, ...], most: int = 6) -> str:
    more = f" (+{len(signature) - most} more)" if len(signature) > most else ""
    return ", ".join(signature[:most]) + more


# How much of the failure a re-land's prompt names: all of it, in practice. The re-landing
# session sees nothing else of the red, and a failure it was not told of lands red again.
RELAND_SHOWN = 40


def _named_path(entry: str) -> str:
    """The file a failure id names: `tests/x.py::test_y`, `lint scripts/x.py`."""
    head = entry.split("::", 1)[0].strip()
    return head.removeprefix("lint ").strip().replace("\\", "/")


def split_failure(
    signature: tuple[str, ...], paths: frozenset[str]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """`(mine, others)`: the ids naming a file the commit touched, or the test of one, and
    the rest, which one red run of a range may owe to the other commits in it. Pure."""
    stems = {Path(p).stem for p in paths}

    def touches(entry: str) -> bool:
        named = _named_path(entry)
        return named in paths or Path(named).stem.removeprefix("test_") in stems

    mine = tuple(entry for entry in signature if touches(entry))
    return mine, tuple(entry for entry in signature if entry not in mine)


def _failure_said(
    signature: tuple[str, ...], paths: frozenset[str], before: frozenset[str] = frozenset()
) -> str:
    """The failure as a re-land's prompt names it: the reverted commit's share first, and
    the rest of the run apart, so a session does not take other commits' reds for its own
    (0b2a2c28); and apart again what was red before the commit landed (69230cf4). With no
    share to tell, the whole failure."""
    earlier = tuple(entry for entry in signature if entry in before)
    own = tuple(entry for entry in signature if entry not in before)
    mine, others = split_failure(own, paths)
    if not mine:
        said = f"The failure: {_shown(own, RELAND_SHOWN)}." if own else ""
    else:
        said = f"The failure in the files that commit touched: {_shown(mine, RELAND_SHOWN)}."
    if mine and others:
        said += (
            " Also red in that run, in files it did not touch, so likely other commits' of the "
            f"range -- fix any your change caused: {_shown(others, RELAND_SHOWN)}."
        )
    if earlier:
        said += (
            " Already red on an older commit before this one landed, so not its doing, though "
            f"the re-land must not land on top of it red: {_shown(earlier, RELAND_SHOWN)}."
        )
    return said.strip()


def reland_task(
    commit: Commit,
    failure: fix_plan.Failure,
    waited: _dt.timedelta = RED_GRACE,
    paths: frozenset[str] = frozenset(),
) -> str:
    """The queue file a revert commits, which is what keeps the work from being lost.

    It carries the change (its sha, which stays reachable on the default branch's history)
    and the failure that took it off (every failing id, the run, how to read its log), so
    the session re-landing it fixes it rather than landing it red again. `paths` are the
    files the commit touched (`touched`), which `_failure_said` sorts the ids by.

    `json.dumps` writes a TOML basic string: the same quotes and the same escapes, and a
    subject can hold either."""
    run = f" The red run: {failure.url}" if failure.url else ""
    log = f"; `gh run view {failure.run_id} --log-failed` has its output" if failure.run_id else ""
    prompt = (
        f"The fix pass reverted {commit.sha} ({commit.subject}) from {failure.base}: "
        f"{failure.workflow} stayed red for {_minutes(waited)} after the fix pass first saw "
        f"it, and that commit was in the range that could have caused it. "
        f"{_failure_said(failure.signature, paths, commit.red_before)}{run}{log}. "
        "Read the reverted work with "
        f"`git show {commit.sha}`, land it again on a new branch with every failure above "
        f"fixed, and ship it, with `Reland-of: {commit.sha}` on a line of its own in the "
        f"intent's body. Do not land it unchanged: it is the change that went red, and a "
        f"re-land that goes red is reverted again with no further try. If the fix is "
        f"to a file vendored from devkit, it cannot be made here: when it is already on "
        f"devkit's main and not in this project's DEVKIT_VERSION, do not land the work yet "
        f"but ship a new file in {QUEUE_DIR.as_posix()} with this same prompt and "
        f'`when = "adopted:<that devkit commit>"`, which waits for the adoption.'
    )
    return f'when = "merged"\nagent = {json.dumps(prompt, ensure_ascii=False)}\n'


def revert_intent(
    commit: Commit,
    failure: fix_plan.Failure,
    tidied: tuple[Commit, ...] = (),
    waited: _dt.timedelta = RED_GRACE,
) -> str:
    """The commit message the ship task commits the revert under."""
    also = (
        f"Tidy's {', '.join(f'`{t.short}`' for t in tidied)} rewrote these lines, so "
        "it goes too; the next tidy formats again.\n\n"
        if tidied
        else ""
    )
    if commit.reland_of:
        after = (
            f"This commit re-landed `{commit.reland_of}` and went red again, so nothing "
            "is queued: it is filed for the devkit session.\n"
        )
    else:
        after = (
            f"`{commit.task.as_posix()}` queues landing this work again with that failure "
            "fixed, once this merges.\n"
        )
    return (
        f'{REVERT_SUBJECT}{commit.subject}"\n\n'
        f"`{commit.short}` is in the range that turned {failure.workflow} red on "
        f"`{failure.base}`, which stayed red for {_minutes(waited)}. The failure: "
        f"{_shown(failure.signature)}.\n\n{also}{after}"
    )


def revert_argv(commit: Commit) -> list[str]:
    """Staged, not committed: the ship task commits it, with the queue file."""
    mainline = ["-m", "1"] if commit.merge else []
    return ["git", "revert", "--no-commit", *mainline, commit.sha]


def green_sha(checkout: Path) -> str:
    """Where `green` stands; "" when it does not exist yet."""
    done = sweep.git_for(checkout)("rev-parse", "--verify", "--quiet", GREEN_REF)
    return (done.stdout or "").strip() if getattr(done, "returncode", 1) == 0 else ""


def read_range(checkout: Path, failure: fix_plan.Failure) -> list[Commit]:
    """`red_range` as git and GitHub have it, read per commit; empty when there is no
    `green` yet, or anything it needs cannot be read: a wrong culprit costs more than a
    pass's wait."""
    if not green_sha(checkout):
        return []
    since = f"{GREEN_REF}..refs/remotes/origin/{failure.base}"
    log = sweep.git_for(checkout)("log", "--first-parent", f"--format={LOG_FORMAT}", since)
    if getattr(log, "returncode", 1) != 0:
        return []
    commits = list(reversed(parse_log(log.stdout)))
    gh = sweep.gh_for(checkout)
    judged = judged_runs(gate_evidence.default_branch_runs(gh, failure.base, limit=RUN_WINDOW))
    verdicts: dict[str, frozenset[str]] = {}
    named: dict[str, frozenset[str]] = {}
    for commit in commits:
        passed, run_id = judged.get(commit.sha, (None, ""))
        if passed:
            verdicts[commit.sha] = frozenset()
        elif passed is False:
            jobs = gate_evidence.read_jobs(gh, run_id)
            if jobs is None:
                return []
            if failed := failed_jobs(jobs):
                verdicts[commit.sha] = failed
                logs = gate_evidence.failed_job_logs(gh, jobs)
                named[commit.sha] = frozenset(fix_plan.signature_from_logs([logs]))
    green = ever_green(gh, judged)
    if green is None:
        return []
    tip_named = frozenset(failure.signature) | named.get(failure.sha, frozenset())
    tip_jobs = verdicts.get(failure.sha, frozenset()) & green
    return with_red_before(commits, red_range(commits, verdicts, tip_jobs, named, tip_named), named)


def ever_green(gh: sweep.Git, judged: dict[str, tuple[bool, str]]) -> frozenset[str] | None:
    """The jobs that passed in any of the newest `GREEN_RUNS_READ` passed runs; None when one
    cannot be read. A job red at the tip and in none of them has never been green here, so
    no commit since turned it red: agent-terminal's E2E job, red on every run from the one
    that added it, had two unrelated commits reverted for it (5d5a12c1). That red is the
    fixer's. A job a passed run skipped reads as not green, which errs toward no revert."""
    names: set[str] = set()
    passed = [run_id for ok, run_id in judged.values() if ok][:GREEN_RUNS_READ]
    for run_id in passed:
        jobs = gate_evidence.read_jobs(gh, run_id)
        if jobs is None:
            return None
        names |= green_jobs(jobs)
    return frozenset(names)


def touched(checkout: Path, commit: Commit) -> frozenset[str]:
    """The paths `commit` changed against its first parent; empty when git cannot say."""
    done = sweep.git_for(checkout)("diff", "--name-only", f"{commit.sha}^1", commit.sha)
    return (
        frozenset((done.stdout or "").split())
        if getattr(done, "returncode", 1) == 0
        else (frozenset())
    )


def tidied_after(checkout: Path, commit: Commit, base: str) -> tuple[Commit, ...]:
    """Tidy's commits after `commit` on `base` that touch a file it touched, newest first."""
    span = f"{commit.sha}..refs/remotes/origin/{base}"
    log = sweep.git_for(checkout)("log", "--first-parent", f"--format={LOG_FORMAT}", span)
    if getattr(log, "returncode", 1) != 0:
        return ()
    mine = touched(checkout, commit)
    return tuple(
        later
        for later in parse_log(log.stdout)
        if later.is_tidy and mine & touched(checkout, later)
    )


def reverted_before(checkout: Path, commit: Commit) -> bool:
    """Whether this sha has had its one revert: its branch is here or on origin, or a PR
    ever headed it. A failed read counts as yes: this is the one question not worth
    guessing at, and the next pass asks again."""
    git, gh = sweep.git_for(checkout), sweep.gh_for(checkout)
    local = git("rev-parse", "--verify", "--quiet", f"refs/heads/{commit.branch}")
    if getattr(local, "returncode", 1) == 0:
        return True
    remote = git("ls-remote", "--heads", "origin", commit.branch)
    if getattr(remote, "returncode", 1) != 0 or (remote.stdout or "").strip():
        return True
    ever = gh("pr", "list", "--head", commit.branch, "--state", "all", "--json", "number")
    if getattr(ever, "returncode", 1) != 0:
        return True
    try:
        return bool(json.loads(ever.stdout or "[]"))
    except ValueError:
        return True


def revert_claim(checkout: Path, commit: Commit) -> str:
    """ "" when this machine holds `commit`'s revert claim, else the record line's tail
    saying why it goes no further this pass. A claim that cannot be made is not taken:
    a commit reverted twice is the incident the claim exists to stop, and the next pass
    asks again."""
    host = fix_findings.harness_events.host_name()
    git = sweep.git_for(checkout)
    attempt = job_claims.claim(git, f"revert-{commit.sha[:12]}", job_claims.REVERT, host)
    if attempt.won:
        return ""
    if attempt.outcome == job_claims.LOST:
        return f"claimed by {attempt.holder or 'another PC'}, which reverts it"
    return f"could not claim its revert ({attempt.said}); a later pass tries again"


def discard(checkout: Path, tree: Path, branch: str) -> str:
    """The disposable tree gone, a half-done revert with it, and its branch too, so a later
    pass can try again: "", or the tail of a record line saying why not."""
    git = sweep.git_for(checkout)
    removed = git("worktree", "remove", "--force", str(tree))
    deleted = git("branch", "-D", branch)
    failed = removed if getattr(removed, "returncode", 1) != 0 else deleted
    if getattr(failed, "returncode", 1) == 0:
        return ""
    return f"; FAILED to discard {tree}: {(getattr(failed, 'stderr', '') or '').strip()}"


def conflicted(said: str) -> str:
    """The paths a failed `git revert` names as conflicting, as a record line's tail: ""
    when it names none."""
    paths = CONFLICT_PATH.findall(said)
    return f" in {', '.join(dict.fromkeys(paths))}" if paths else ""


def _write(tree: Path, relative: Path, text: str) -> None:
    (tree / relative).parent.mkdir(parents=True, exist_ok=True)
    (tree / relative).write_text(text, encoding="utf-8")


def _file_second_red(
    project: str, commit: Commit, failure: fix_plan.Failure, journal: fix_findings.Journal
) -> None:
    """A re-land that went red too: nothing is queued, so the devkit session has it."""
    said = f"{commit.sha} {commit.subject}\nRe-lands {commit.reland_of}\n{failure.signature}\n"
    fix_findings.file(
        journal,
        "reland-red-again",
        project,
        f"{project}: re-landed work went red again; reverted, and no further re-land queued",
        fix_findings.evidence_file(said, journal.devkit_dir, "reland-red-again"),
    )


def revert_one(
    project: str,
    checkout: Path,
    commit: Commit,
    failure: fix_plan.Failure,
    journal: fix_findings.Journal,
    waited: _dt.timedelta = RED_GRACE,
) -> str:
    """Revert `commit`, and the tidy commits that rewrote its lines, in a fresh tree left as
    an intent for the ship task; the record's line. `waited` is how long the red stood."""
    where = f"{project} {commit.short}"
    tree, branch = fix_trees.cut_fresh_tree(checkout, commit.branch, failure.base)
    if tree is None:
        return f"{where} -- FAILED to cut {branch} off origin/{failure.base}"
    tidied = tidied_after(checkout, commit, failure.base)
    for step in (*tidied, commit):
        undone = ship_intent.run_quiet(revert_argv(step), cwd=tree)
        if undone.returncode != 0:
            paths = conflicted(f"{undone.stdout or ''}{undone.stderr or ''}")
            left = discard(checkout, tree, branch)
            return (
                f"{where} -- conflicts with {failure.base}{paths}: aborted, left to its "
                f"fixer; a later pass tries again{left}"
            )
    nothing = ship_intent.run_quiet(["git", "diff", "--cached", "--quiet"], cwd=tree)
    if nothing.returncode == 0:
        return f"{where} -- already undone on {failure.base}{discard(checkout, tree, branch)}"
    if commit.reland_of:
        _file_second_red(project, commit, failure, journal)
    else:
        _write(tree, commit.task, reland_task(commit, failure, waited, touched(checkout, commit)))
    _write(tree, fix_reports.ORIGIN_FILE, "fix-pass\n")
    _write(tree, ship_intent.INTENT_FILE, revert_intent(commit, failure, tidied, waited))
    return f"{where} -- reverting {commit.subject}: {branch} left to the ship task"


def revert_range(
    ctx: fix_loop.Context, failure: fix_plan.Failure, journal: fix_findings.Journal
) -> list[str]:
    """Every commit of `failure`'s red range, newest first, once it is `overdue`. A fixer
    still at the red holds it past the grace, said in a line, to `RED_CEILING`."""
    project, checkout = failure.project, ctx.root / failure.project
    commits = read_range(checkout, failure)
    if not commits:
        return []
    seen = red_seen.first_seen(
        ctx.devkit_dir, project, red_seen.REVERT, commits[-1].sha, ctx.now, ctx.writes
    )
    if not overdue(seen, ctx.now):
        return []
    fixer = fix_ledger.fixer_at_branch(failure, fix_ledger.read_ledger(ctx.ledger_path), ctx.now)
    if fixer and not overdue(seen, ctx.now, fixing=True):
        waited = _minutes(ctx.now - seen)
        return [f"{project} -- red {waited}; the fixer sent at {fixer} holds the revert"]
    named = [c for c in candidates(commits) if not queue_only(touched(checkout, c))]
    if len(named) > MOST_REVERTS:
        detail = f"{project}: a red range too long to revert; `green` may have stopped moving"
        fix_findings.file(journal, "revert-range-long", project, detail)
        return [f"{project} -- {len(named)} commits in the red range: filed, none reverted"]
    lines: list[str] = []
    for commit in reversed(named):
        if reverted_before(checkout, commit):
            continue
        if ctx.writes and (held := revert_claim(checkout, commit)):
            lines.append(f"{project} {commit.short} -- {held}")
        elif ctx.writes:
            lines.append(revert_one(project, checkout, commit, failure, journal, ctx.now - seen))
        else:
            lines.append(f"{project} {commit.short} -- would revert: {commit.subject}")
    return lines


def tend(
    ctx: fix_loop.Context, failures: list[fix_plan.Failure], journal: fix_findings.Journal
) -> list[str]:
    """The fix pass's step: `revert_range` for each direct-flow default branch that is red
    on evidence that implicates a commit; lines for the record."""
    lines: list[str] = []
    for failure in failures:
        if failure.project in ctx.direct and revertible(failure):
            lines += revert_range(ctx, failure, journal)
    return lines


def mark_tidy_lapsed(
    ctx: fix_loop.Context, failures: list[fix_plan.Failure]
) -> list[fix_plan.Failure]:
    """`failures`, each red `fix_plan.owned_by_tidy` would skip marked `tidy_lapsed` once
    `fix_plan.TIDY_GRACE` has passed since a pass first saw it. The plan is pure, so what
    the state file says reaches it on the failure. `green` standing still is what makes
    it the same red: the signature alone comes back on a later, unrelated day."""

    def lapsed(failure: fix_plan.Failure) -> bool:
        if not fix_plan.owned_by_tidy(failure, ctx.direct):
            return False
        key = f"{green_sha(ctx.root / failure.project)} {' '.join(failure.signature)}"
        seen = red_seen.first_seen(
            ctx.devkit_dir, failure.project, "tidy", key, ctx.now, ctx.writes
        )
        return ctx.now - seen >= fix_plan.TIDY_GRACE

    return [replace(f, tidy_lapsed=True) if lapsed(f) else f for f in failures]
