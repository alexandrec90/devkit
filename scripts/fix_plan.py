#!/usr/bin/env python3
"""Which red things get an agent, which get one agent between them, and which get none.

`fix-prs.py` used to ask the person: tick the checkouts, tick the PRs, pick the agent.
The ticking was the expensive part, and not in clicks. Eight consumers went red on the
same v0.11.21 adoption for one cause -- a vendored test that started demanding coverage
of a project-owned file -- and each ticked row was a fresh session rediscovering that
cause from nothing. The dropdown could not say "these six are one defect", so nobody did.

This module is the decision the dropdown could not make, as pure functions over the
shapes `gh` returns, so `tests/test_fix_plan.py` drives every branch without a network:

- **A failure signature** is what the gate actually said: the pytest ids in its
  `FAILED` lines, or the lint findings, or -- when no artifact came down -- the failed
  job and step names. A merge conflict is a signature of its own. Two PRs with the same
  signature are, until proven otherwise, one problem.
- **One signature of vendored tests across two or more projects goes to devkit,
  once.** `scripts/hooks/tests/` is byte-identical in every consumer, so a test there
  failing in several of them is a devkit defect by construction, and the fix -- the
  test, the vendored file, or the template behind the project-owned file it names --
  belongs upstream. The same fix made eight times in eight consumers is the cost this
  file exists to refuse.
- **A PR behind its base is updated, not fixed.** Its gate ran against a base that
  has moved, so what it says may already be fixed on the base; the pass updates the
  branch and reads the new run next time. No session is spent on it.
- **A nightly red before its base's tip is re-run, not fixed**, for the same reason:
  the pass dispatches the workflow on the tip and reads that run next time. **A gate
  whose only red jobs never got a runner is re-run too** (`gh run rerun --failed`):
  no step ran, so there is nothing for a session to read and nothing in the code to fix.
- **Three shapes are never dispatched.** A release PR is red by construction
  (`RELEASING.md`: `test_fallback_devkit_ref_tracks_the_newest_tag` fails until the
  tag exists, and `release-pipeline.py` judges exactly that red), so an agent sent at
  it can only fail or force -- and so is the default branch at the release commit,
  until the tag points at it. An adoption PR for a tag that is no longer the newest is
  superseded -- `upgrade-project.py` closes it on its next pass -- so fixing it would
  land a vendored copy the next sweep immediately replaces.
- **What the session is told** is `fix_prompts.py`, one function per shape.
- **A PR against a red default branch is held**, out loud, for the base's fixer: it
  inherits the base's failure, and one pass sent a base and two of its PRs three
  sessions in one second for one cause.
- **The direct flow differs twice** (`plan`'s `direct`): a resolver is not held behind a
  red base, and a default branch red on nothing but what tidy rewrites sends no one.
- **The ledger** (`fix_ledger.py`) is what makes a second click safe: every dispatch is
  recorded against the commit it was observed on, so clicking again sends nothing at a
  failure an agent is already on.

Stdlib only, and no `gh`: the evidence arrives as arguments. `scripts/gate_evidence.py`
is the half that asks GitHub.
"""

from __future__ import annotations

import ast
import datetime as _dt
import functools
import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "precommit"))
import harness_triage
import task_branch as tb
from _loader import load_by_path

# The sources of red this plans for. A `COMMIT` is a session's intent the fix pass
# could not commit: the commit stage refused it, and the branch is the worktree it sits in.
# A `BRANCH` is a default branch whose own gate is red: a push landed red, so nothing
# rebased onto it can be green and every PR against it inherits the failure.
PR = "pr"
NIGHTLY = "nightly"
COMMIT = "commit"
BRANCH = "branch"
# A `LOCAL` is a default branch red in the scheduled local end-to-end run
# (`e2e_results.py`): the tests no hosted runner can run, run on this machine. It is a
# red default branch in every way the plan cares about, read off a file, not a run.
LOCAL = "local"
# The `workflow` of a `LOCAL` from the medium tier (`tier-pass.py`), which runs the
# project's own tests here rather than its end-to-end script. Spelled here because
# `e2e_results` imports this module, and `local_name` reads it.
MEDIUM_TIER = "Medium Tier"
# The `workflow` of a `LOCAL` from the runtime health check (`runtime_health.py`): what
# the project's installed programs crashed on or logged as an error on this machine.
RUNTIME_HEALTH = "Runtime Health"
# The `workflow` of a `LOCAL` from a red deploy (`deploy_merged.py`): what merged is not
# installed on this machine, so nothing downstream of the install is about the code now.
DEPLOY = "Deploy"
# The harness-defect ledger's open backlog (`harness_triage.py`), as one failure for the
# devkit session: every entry on it is a devkit defect, whichever project filed it.
LEDGER = "ledger"
# What Dependabot cannot do for a project (`fix_dependabot.py`): its update runs failing,
# and security alerts no PR answers. One per project, keyed by what it names rather than
# by a commit, so a merge to the base is not a reason to send again.
DEPENDABOT = "dependabot"
# The head every Dependabot PR is opened from: a red one is an ordinary PR to fix, but
# it counts against the same daily cap (`fix_budget.DEPENDABOT_DAILY`).
DEPENDABOT_BRANCH = "dependabot/"
# How `fix_dependabot` spells the two kinds of entry in a DEPENDABOT signature: an alert
# no PR answers, and a run that failed because a path dependency cannot be fetched.
ALERT_ENTRY = "alert "
UNFETCHABLE_ENTRY = "unfetchable path dependency "
# And how `update_coverage` spells its five: a runtime pinned behind its newest settled
# release, a manifest no `dependabot.yml` entry reads, a library locked behind a settled
# release, an ignore with no date to look again, and a compose service a major behind.
RUNTIME_ENTRY = "runtime "
UNCOVERED_ENTRY = "uncovered "
LIBRARY_ENTRY = "library "
HOLD_ENTRY = "hold "
SERVICE_ENTRY = "service "
COVERAGE_ENTRIES = (RUNTIME_ENTRY, UNCOVERED_ENTRY, LIBRARY_ENTRY, HOLD_ENTRY, SERVICE_ENTRY)
# The file under `EVIDENCE_DIR` a DEPENDABOT fixer reads first: every alert and job, in full.
DEPENDABOT_EVIDENCE = "dependabot.md"

# The one test a release commit fails by construction, and the reason a red default
# branch is not always red: `release-pipeline.py` bumps `FALLBACK_DEVKIT_REF` to a tag
# that does not exist until the release workflow cuts it on the same commit. That
# workflow spells the same name as `EXPECTED_RED_TEST`; a test pins the two together.
RELEASE_TEST = "test_fallback_devkit_ref_tracks_the_newest_tag"

# What a decision does with its failures.
DISPATCH = "dispatch"  # one agent, in a worktree on the failure's own branch
RESOLVE = "resolve"  # the same worktree, a conflict-only prompt, and nothing about the gate
UPSTREAM = "upstream"  # one agent in devkit, for a signature shared across consumers
UPDATE = "update"  # no agent: the PR is behind its base, so update it and let the gate re-run
# no agent: a nightly's red run predates the tip, so run it there first; or no job of a
# run's first attempt started a step, or GitHub said no runner took its red jobs
# (`lost_runs`), so re-run its failed jobs (`reruns_in_place`)
RERUN = "rerun"
SKIP = "skip"  # nothing, and the note says why
HOLD = "hold"  # nothing this pass: its base is red, and the base's fixer goes first
# The actions that are one GitHub call and no session: free, so never rationed.
NO_SESSION = (UPDATE, RERUN)

# A default branch's gate verdict beside True and False: a run at the tip that has not
# finished. Not a hold reason -- the verdict before it stands -- and not "unreadable".
RUNNING = "running"

# Where the vendored test tier lives in every consumer. A failing id under it is a
# devkit defect by construction, because the file is byte-identical everywhere.
VENDORED_TESTS = "scripts/hooks/tests/"

# The files every project keeps its own copy of (`scripts/CLAUDE.md`, "Never vendored"):
# rendered once from `templates/`, then the project's. A vendored test that checks one
# is byte-identical everywhere and what it judges is not -- sports_betting #67 was red
# on the vendored lint-runner contract because its own `scripts/lint-all.py` failed it,
# and the devkit session it was folded into could change nothing that would turn it
# green (`project_owned_subject`).
INSTRUCTIONS = "CLAUDE.md"
PROJECT_OWNED = (
    INSTRUCTIONS,
    "scripts/lint-all.py",
    "scripts/run-tests.py",
    ".devkit.toml",
    ".claude/settings.json",
)

# Vendored tests red only because the project lacks tests it owes: the dashboard gate
# (`.claude/rules/dashboards.md`), red until the project writes its own `dashboard_e2e`
# and `dashboard_perf` tests. Byte-identical everywhere, yet no devkit change can turn
# it green: shared by every consumer an adoption turned the switch on in, it is still
# one fixer per project, as `e2e_results.MISSING` is. `fix_cycle.classify` reads it too.
# Here because `plan` folds a shared vendored red upstream before `classify` is asked:
# on 2026-12-05 the v0.11.116 adoption turned it on in five consumers, and the fold
# sent one devkit session at a red only those five could clear. The scripts gate is the
# same shape: red until the project lists its own scripts, which no devkit change can do.
OWED_TESTS = frozenset(
    {
        f"{VENDORED_TESTS}test_dashboard_tests.py::test_this_repo_keeps_its_dashboard_tests",
        f"{VENDORED_TESTS}test_script_index.py::test_this_repo_lists_every_script",
    }
)


def owes_its_own_tests(sig: tuple[str, ...]) -> bool:
    """Red only on `OWED_TESTS`: tests the project has not written yet, anywhere it runs."""
    ids = [entry for entry in sig if entry != CONFLICT]
    return bool(ids) and all(entry in OWED_TESTS for entry in ids)


def folds_upstream(sig: tuple[str, ...], projects: Iterable[str]) -> bool:
    """One vendored red in two or more projects is one devkit session, unless what is
    red is tests each project owes: then no devkit change can turn any of them green."""
    return is_vendored(sig) and len(set(projects)) >= 2 and not owes_its_own_tests(sig)


REPO_ROOT = Path(__file__).resolve().parents[1]

# `release.py`'s branch namespace. The PR gate on one of these is red by design.
RELEASE_PREFIX = "release/"

# The signature a conflicted PR carries, beside whatever its gate said.
CONFLICT = "merge conflict"
# What a job GitHub never gave a runner is signed with, after its name: it ran no step,
# so there is no step name, test id or log line to sign it by.
NO_RUNNER = "no runner acquired"
# What a job GitHub refused to start over the account's Actions billing is signed with,
# after its name. productivity-tracker #3 and social-scraper #108 were red on nothing
# else, the shared signature folded them into a devkit session, and that session could
# only report that a payment had failed: no fixer, re-run or code change turns it green.
NO_BILLING = "refused by the account's Actions billing"
# The step it takes, which only the account's owner can (`harness_triage.PERSON_STEP`).
BILLING_STEP = (
    "settle the GitHub account's Actions billing (Settings > Billing and plans: the failed "
    "payment or the spending limit), then re-run the red gates"
)

# Where the evidence lands inside the worktree the agent opens in. Under `logs/`
# because every project ignores that directory, so nothing here can be committed.
EVIDENCE_DIR = "logs/gate"

# pytest's short-summary line, `FAILED tests/x.py::test_y - AssertionError: ...`. The
# id alone is the signature: the message carries a line number or a value that changes
# between two runs of the same failure. A fixture or a collection failure prints as
# `ERROR tests/x.py::test_y - ...`; held to a Python path, because `ERROR <word>` is also
# what a logger prints, and the first word of a message is no test.
FAILED_LINE = re.compile(r"^(?:FAILED|ERROR(?= \S+\.py)) (\S+)")
# ruff (`path:1:2: E501 ...`) and mypy (`path:1: error: ...`) both start with the file
# and a line; the file is the stable part.
LINT_LINE = re.compile(r"^(\S+?\.\w+):\d+(?::\d+)?: (?:error|[A-Z]{1,4}\d{3,4})\b")
# ruff's default `full` format names the file on its own line under the rule
# (`  --> path:1:2`), and detect-secrets on `Location:    path:1`. Missing both, two
# consumers red on their own code fell back to the job names every gate shares, read as
# one harness failure and went to a devkit session with nothing to fix (edb01a3c).
WHERE_LINE = re.compile(r"^\s*(?:-->|Location:)\s+(\S+?):\d+(?::\d+)?\s*$")
# vitest and jest: ` FAIL  src/a.test.ts > suite > case`, or the file alone when it
# failed to load. The id keeps vitest's ` > ` path, which is as stable as pytest's `::`.
JS_FAIL_LINE = re.compile(r"^\s*FAIL\s+(\S+\.(?:test|spec)\.[cm]?[jt]sx?(?: > .+)?)\s*$")
# What `gh run view --log-failed` puts before each line -- `job<TAB>step<TAB>timestamp ` --
# and the colour codes a runner leaves in. Stripped before the patterns above are tried,
# since every one of them is anchored at the line's start.
LOG_PREFIX = re.compile(r"^([^\t]*)\t[^\t]*\t\d{4}-\d\d-\d\dT[\d:.]+Z ?")
ANSI = re.compile(r"\x1b\[[0-9;]*m")
# pytest's `----- Captured stdout call -----` opens what a test printed, and the next
# `_____ test_name _____` or `===== ... =====` banner closes it. A test that drives a
# runner prints `FAILED <id>` lines on purpose -- agent-terminal's `fake_pytest` did, and
# the dispatch named `tests/x.py::y`, no test at all (3320be4a) -- so those lines are
# what the test said, not what failed.
CAPTURED_OPEN = re.compile(r"^-{3,} Captured \w+(?: \w+)? -{3,}\s*$")
CAPTURED_CLOSE = re.compile(r"^(?:_{3,} .+ _{3,}|={3,}.*={3,})\s*$")
# What a job with no steps at all carries after its name in a signature.
UNSTARTED = "(never started a step)"

# What `is_tidy_owned` recognises: what the post-merge tidy of a direct-flow project
# rewrites, so a red default branch made of nothing else needs no session. The step of
# devkit's own gate that runs `ruff format --check`; the vendored test that compares the
# Codex mirror with its source, and the one hook that says the same in devkit's config.
FORMAT_STEP = "Format"
MIRROR_TEST = (
    "scripts/hooks/tests/test_sync_codex_context.py"
    "::test_the_committed_mirror_is_its_source_byte_for_byte"
)
# A generated gate has no step of its own for formatting: it fails in a step that runs
# many checks, whose name says nothing of which (`job / Run every hook over the whole
# repo`, `job / Lint`). Those are read by the hooks their own job's log names
# (`failed_hooks`).
HOOK_STEPS = (
    "Run every hook over the whole repo",
    "Lint",
    "Lint + typecheck via the wrapper devkit ships",
)
TIDY_HOOKS = frozenset(
    {
        "ruff-format",
        "trailing-whitespace",
        "end-of-file-fixer",
        "mixed-line-ending",
        "codex-skill-mirror",
    }
)
# pre-commit's report of a hook that failed, and `ruff format --check`'s of a file it
# would change, which `lint-all.py` prints without naming a hook.
HOOK_ID_LINE = re.compile(r"^- hook id: (\S+)")
WOULD_REFORMAT = re.compile(r"^Would reformat: ")
# `lint-all.py`'s artifact, which carries no log prefix to say whose it is, and the job a
# generated gate runs it in. Any other text with no prefix belongs to no job.
LINT_ARTIFACT = "# source: scripts/lint-all.py"
LINT_JOB = "Lint"
# How long a direct-flow default branch red on what tidy rewrites waits for tidy, from when
# a pass first saw it (`red_seen.py`). Tidy cannot land everything: it restores
# `.github/workflows` before staging, so whitespace there stays red through every merge,
# and past this it is a failure like any other.
TIDY_GRACE = _dt.timedelta(hours=1)


@dataclass(frozen=True)
class Failure:
    """One red thing, with everything the plan and the prompt need to know about it."""

    kind: str  # PR, NIGHTLY, COMMIT, BRANCH, LOCAL, LEDGER or DEPENDABOT
    project: str  # the checkout name in the workspace registry
    number: int  # PR number, or the tracker issue's number for a nightly; 0 otherwise
    title: str
    url: str
    head: str = ""  # PR head branch; empty for a nightly, which has no branch yet
    base: str = ""  # the branch a fix merges into
    sha: str = ""  # PR head sha the evidence was read at
    run_id: str = ""  # the workflow run the evidence came from
    workflow: str = ""  # nightly only: the workflow's name, from the issue title
    reason: str = ""  # `broken_pr_menu.broken_reason`, for a PR
    signature: tuple[str, ...] = ()
    evidence: str = ""  # the directory the run's artifacts were downloaded to
    behind: bool = False  # PR only: its head lacks the base's tip, so its gate is stale
    # PR only: GitHub calls it conflicting and git merges it with the base cleanly, so it
    # is updated by a merge the pass pushes, not by a resolver or `gh pr update-branch`.
    merges_clean: bool = False
    # PR only: the runs behind its failing checks, off the rollup, for when the gate
    # workflow's own run list has nothing at this sha -- a required check from another
    # workflow, a consumer whose gate is named differently.
    check_runs: tuple[str, ...] = ()
    # PR only: `(name, url)` for each failing check that is no GitHub Actions run -- a
    # Cloudflare Workers Builds check, any app's status -- whose log `gh` cannot fetch
    # and only its details URL holds (`gate_evidence.outside_checks`, c5153bba).
    outside_checks: tuple[tuple[str, str], ...] = ()
    # COMMIT only: the worktree the refused intent sits in, which is where the fixer opens.
    tree: str = ""
    # PR only: it changed within `gate_evidence.SETTLES_AFTER` (`SETTLING_WHY`).
    settling: bool = False
    # NIGHTLY and LOCAL: origin/<base>'s tip when the evidence was read, which the red run at
    # `sha` may predate; whether a run of the workflow at that tip is still going (a BRANCH
    # says that too, of a red under the tip); and the workflow's file when it takes
    # `workflow_dispatch`, so the pass can run it there.
    tip: str = ""
    tip_running: bool = False
    rerun_file: str = ""
    # LOCAL, medium tier: the last commit the tier judged green, the good end of the range
    # its fixer bisects; "" when it has judged none. `green_at` is the BRANCH field below.
    green_sha: str = ""
    # LOCAL, medium tier: the commit a failure that came back was first seen on, the bad
    # end of that range and what the ledger keys it under; `sha` stays the run the hold
    # compares with `tip`. "" for a red seen once.
    first_seen: str = ""
    # LEDGER only: each group's claim across PCs (`fix_backlog.group_claim`), which
    # `fix_claims.Turn.held` takes before the session goes, since one defect filed on two
    # PCs is one group on both.
    claims: tuple[str, ...] = ()
    # LOCAL, runtime health only: the commit this machine deployed cleanly after the red
    # run started (`runtime_health.redeployed`), whose install cut the window the red was
    # read in; "" when nothing was installed since.
    redeployed: str = ""
    # LOCAL, runtime health only: the commit whose deploy failed here and has not passed
    # since (`runtime_health.undeployed`), so the red may be of code already replaced on
    # the default branch; "" when the last deploy passed or there was none.
    deploy_failed: str = ""
    # LOCAL, runtime health only: the tip origin moved to since a red that names only
    # acceptance checks (`runtime_health.rechecked`); "" when any finding is not one.
    overtaken: str = ""
    # DEPENDABOT coverage only: how many days its oldest gap has been open
    # (`update_coverage`), which `fix_cycle.send_rank` orders by.
    days_waiting: float = 0.0
    # LOCAL, medium tier only: why this machine's tier cannot re-test the tip, in fixed
    # text (`tier_state.disk_held` -> `RETEST_HELD_FOR_DISK`); "" when nothing holds it.
    retest_held: str = ""
    # LOCAL, medium tier only: this red came back at a later tip (`first_seen`) and the
    # dispatch ledger holds no session sent at it (`fix_red.mark_unsent`).
    unsent: bool = False
    # BRANCH: when the gate last passed on the branch (`gate_evidence.last_green`), ISO,
    # among the runs read; "" when none of them did. A red deploy: when one last passed
    # here (`deploy_merged.green_at`), and a runtime health red: when the check last did
    # (`e2e_results.Result.last_passed`). Sessions sent at this problem before then were at
    # another failure that was fixed (`fix_budget.since_for`).
    green_at: str = ""
    # PR or BRANCH: the runs read whose only red jobs GitHub never gave a runner
    # (`gate_evidence.runner_lost`), set only when that is every run read. Such a run is
    # re-run (`gh run rerun --failed`), not fixed: nothing in the code made it red.
    lost_runs: tuple[str, ...] = ()
    # The run's attempt, read only when its signature `is_runner_side`; 0 when not read.
    attempt: int = 0
    # Red, and `gh` answered nothing for its run's jobs (`gate_evidence.reread`): a read
    # that failed, not a run that names nothing, so it is skipped and read again.
    unread: bool = False
    # BRANCH only: `(job, hook)` for each pre-commit hook its logs name as failed
    # (`failed_hooks`), which a step-level signature cannot say. Read by `is_tidy_owned`.
    hooks: tuple[tuple[str, str], ...] = ()
    # BRANCH only: red on what tidy rewrites for longer than `TIDY_GRACE`, so it is an
    # ordinary failure now. Set by the pass, which holds the first-seen state.
    tidy_lapsed: bool = False


@dataclass(frozen=True)
class Decision:
    action: str
    note: str
    failures: tuple[Failure, ...]


# --- the signature ------------------------------------------------------------------


def signature_from_logs(texts: Iterable[str]) -> tuple[str, ...]:
    """The failing test ids and lint findings across every artifact, sorted, deduped,
    leaving out what a test printed (`uncaptured`)."""
    found = {entry for text in texts for line in uncaptured(str(text)) if (entry := _entry(line))}
    return tuple(sorted(found))


def uncaptured(text: str) -> list[str]:
    """The lines of `text` outside pytest's `Captured ...` sections."""
    kept: list[str] = []
    inside = False
    for raw in text.splitlines():
        line = ANSI.sub("", LOG_PREFIX.sub("", raw))
        if CAPTURED_OPEN.match(line):
            inside = True
        elif CAPTURED_CLOSE.match(line):
            inside = False
        elif not inside:
            kept.append(raw)
    return kept


def _entry(raw: str) -> str:
    """The signature entry one log line names, past a job log's prefix; "" for none."""
    line = ANSI.sub("", LOG_PREFIX.sub("", raw))
    if failed := FAILED_LINE.match(line):
        return failed.group(1)
    if js := JS_FAIL_LINE.match(line):
        return js.group(1).strip()
    if lint := LINT_LINE.match(line) or WHERE_LINE.match(line):
        return f"lint {lint.group(1)}"
    return ""


def signature_from_jobs(jobs: Iterable[dict]) -> tuple[str, ...]:
    """`job / step` for every failed step, when no artifact says anything finer.

    A failed job with no failed step named contributes its own name, so a run that
    failed outside any step still has a signature rather than an empty one that would
    match every other artifact-less failure. A job with no steps at all never started
    one, and says so (`UNSTARTED`): failed, or cancelled while nothing else failed --
    carameli's PR Gate run 37363944090 failed on one job no hosted runner ever picked up,
    `cancelled` with zero steps, and its fixer was sent out with "see the run". A
    cancelled job beside a real failure is that failure's collateral, and left out.
    """
    found: set[str] = set()
    unstarted: set[str] = set()
    for job in jobs:
        if not isinstance(job, dict):
            continue
        conclusion = str(job.get("conclusion", "")).lower()
        name = str(job.get("name", "?"))
        steps = [s for s in job.get("steps", []) or [] if isinstance(s, dict)]
        if not steps and conclusion in ("failure", "cancelled"):
            (found if conclusion == "failure" else unstarted).add(f"{name} {UNSTARTED}")
        elif conclusion == "failure":
            failed = [s for s in steps if str(s.get("conclusion", "")).lower() == "failure"]
            found.update([f"{name} / {s.get('name', '?')}" for s in failed] or [name])
    return tuple(sorted(found or unstarted))


def is_unstarted(sig: tuple[str, ...]) -> bool:
    """Every entry is a job that never started a step: a runner never acquired, or a
    `runs-on`/`if:` that never let it start -- nothing a session can read code for."""
    return bool(sig) and all(entry.endswith(UNSTARTED) for entry in sig)


# The steps GitHub's runner runs before any the workflow names: a job red in one of them
# failed to be stood up, which no line of the repo took part in. social-scraper #90 and
# #91 were each red on `Tests / Initialize containers` alone -- public ECR answered the
# postgres service image's pull with `toomanyrequests` -- and each was sent a fixer.
RUNNER_STEPS = ("Set up job", "Initialize containers")
# The name GitHub gives an unnamed `uses: actions/checkout@<ref>` step. It fetches the
# commit before any line of it runs, so its red is the network's: personal-website's
# run 50486206525 failed it with "Failed to connect to github.com port 443" on every
# retry, and the pass reverted #60 for it (adbeb045).
CHECKOUT_STEP = "Run actions/checkout@"


def is_runner_step(step: str) -> bool:
    """A step no line of the repo takes part in: the runner's own (`RUNNER_STEPS`), or
    the checkout that fetches the commit (`CHECKOUT_STEP`)."""
    return step in RUNNER_STEPS or step.startswith(CHECKOUT_STEP)


def is_runner_side(sig: tuple[str, ...]) -> bool:
    """Every entry is a job none of whose workflow steps ran: one that never started a
    step (`is_unstarted`), or one that failed in a step of the runner's (`is_runner_step`)."""
    return bool(sig) and all(
        entry.endswith(UNSTARTED) or (" / " in entry and is_runner_step(entry.rpartition(" / ")[2]))
        for entry in sig
    )


def is_billing_refused(sig: tuple[str, ...]) -> bool:
    """Every entry is a job GitHub refused to start over billing (`NO_BILLING`)."""
    return bool(sig) and all(entry.endswith(f" / {NO_BILLING}") for entry in sig)


def signature(conflicted: bool, texts: Iterable[str], jobs: Iterable[dict]) -> tuple[str, ...]:
    """The whole signature: the conflict, then the finest evidence available."""
    parts = [CONFLICT] if conflicted else []
    fine = signature_from_logs(texts)
    parts.extend(fine or signature_from_jobs(jobs))
    return tuple(parts)


def names_nothing(sig: tuple[str, ...]) -> bool:
    """No test id, lint line or failed step in it: a conflict alone is no evidence."""
    return not [entry for entry in sig if entry != CONFLICT]


@functools.cache
def vendored_paths() -> frozenset[str] | None:
    """`sync-devkit.py`'s MANIFEST beside this file; None when it cannot be read.

    Read from the tool itself, as `new-project.py` does, so there is no second list to
    forget. None falls back to the directory prefix alone -- the answer before this
    existed -- rather than calling every path project-owned.
    """
    try:
        module = load_by_path(
            "_fix_plan_manifest", Path(__file__).resolve().parent / "sync-devkit.py"
        )
        return frozenset(module.MANIFEST) | frozenset(module.gated_source_paths())
    except (OSError, AttributeError, ImportError, SyntaxError):
        return None


def entry_path(entry: str) -> str:
    """The file a signature entry names: `lint a.py`, `a.py::test_b` and `a.test.ts > b`
    name `a.py`, `a.py` and `a.test.ts`."""
    return entry.removeprefix("lint ").split("::", 1)[0].split(" > ", 1)[0]


def in_vendored_tier(entry: str, prefixes: tuple[str, ...] = (VENDORED_TESTS,)) -> bool:
    """The entry names a file under `prefixes` that devkit actually ships.

    A directory prefix is not enough: a consumer keeps its own tests beside the vendored
    ones -- carameli's `scripts/hooks/tests/test_codex_hooks_contract.py` is deliberately
    not in the MANIFEST -- and one of those red on an adoption is the project's to fix on
    its adoption branch, not a devkit session's on a fresh branch that cannot reach it.
    A prefix that is itself a file (`.pre-commit-config.yaml`) is taken as named.
    """
    path = entry_path(entry)
    if not path.startswith(prefixes):
        return False
    known = vendored_paths()
    return known is None or path in known or path in prefixes


def is_vendored(sig: tuple[str, ...]) -> bool:
    """Every id in the signature is a vendored test -- the shape that belongs upstream."""
    return bool(sig) and all(in_vendored_tier(entry) for entry in sig)


def project_owned_subject(entry: str, root: Path = REPO_ROOT) -> str:
    """The project-owned file the vendored test `entry` reads, or "" when it names none.

    Read off devkit's copy of the test, which is the consumer's byte for byte: the path
    spelled whole as a string, or every segment of it spelled as one (`REPO_ROOT /
    "scripts" / "lint-all.py"`). The docstring is skipped -- a test of a vendored file may
    *mention* a runner -- and so is a test devkit no longer has: unreadable is "", so the
    failure stays devkit's, the answer before this existed.
    """
    path, _, rest = entry.partition("::")
    name = rest.rsplit("::", 1)[-1].split("[", 1)[0]
    if not name or not in_vendored_tier(entry):
        return ""
    try:
        source = (root / path).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return ""
    said = _spelled_by(source, name)
    return next(
        (owned for owned in PROJECT_OWNED if owned in said or set(owned.split("/")) <= said), ""
    )


def _spelled_by(source: str, name: str) -> set[str]:
    """Every string the function `name` in `source` spells outside its docstring, and
    `INSTRUCTIONS` when a function of the same file it calls spells that one.

    One call deep, and for that file alone: the instruction contracts name it only inside
    `_instruction_files()`, and tvshell's own 500-line `CLAUDE.md` went to a devkit session
    for it. A helper's other strings are fixtures as often as they are the subject.
    """
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return set()
    functions: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            functions.setdefault(node.name, node)
    if name not in functions:
        return set()
    nodes = _body_nodes(functions[name])
    called = {n.func.id for n in nodes if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
    helpers = (_strings(_body_nodes(functions[c])) for c in called & functions.keys())
    return _strings(nodes) | ({INSTRUCTIONS} & set().union(*helpers))


def _body_nodes(function: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.AST]:
    """Every node of `function`'s body but its docstring."""
    body = function.body[1:] if ast.get_docstring(function) is not None else function.body
    return [node for statement in body for node in ast.walk(statement)]


def _strings(nodes: Iterable[ast.AST]) -> set[str]:
    return {n.value for n in nodes if isinstance(n, ast.Constant) and isinstance(n.value, str)}


def is_release_red(sig: tuple[str, ...]) -> bool:
    """The signature is the newest-tag test and nothing else: a release commit's red."""
    return bool(sig) and all(entry.rsplit("::", 1)[-1] == RELEASE_TEST for entry in sig)


def failed_hooks(texts: Iterable[str]) -> tuple[tuple[str, str], ...]:
    """`(job, hook)` for each pre-commit hook these logs name as failed, sorted, deduped;
    `ruff format --check` reporting a file counts as its hook. The job is the log prefix's,
    "" for a text that has none and says nothing else. Kept out of the signature, which
    groups failures across every project: only the direct flow asks which hook it was."""
    found: set[tuple[str, str]] = set()
    for text in texts:
        fallback = LINT_JOB if str(text).startswith(LINT_ARTIFACT) else ""
        for raw in str(text).splitlines():
            prefixed = LOG_PREFIX.match(raw)
            job = prefixed.group(1) if prefixed else fallback
            line = ANSI.sub("", LOG_PREFIX.sub("", raw))
            if hook := HOOK_ID_LINE.match(line):
                found.add((job, hook.group(1)))
            elif WOULD_REFORMAT.match(line):
                found.add((job, "ruff-format"))
    return tuple(sorted(found))


def is_tidy_owned(sig: tuple[str, ...], hooks: Iterable[tuple[str, str]] = ()) -> bool:
    """Every entry is formatting or the Codex mirror, both of which the post-merge tidy of
    a direct-flow project rewrites. `hooks` is `failed_hooks`' answer: an entry for a
    step that runs many checks counts only when its own job's logs name hooks and each is
    tidy's, so a log that says nothing reads as not tidy's, and a fixer goes. A hook another
    job names says nothing about this one."""
    by_job: dict[str, set[str]] = {}
    for job, hook in hooks:
        by_job.setdefault(job, set()).add(hook)

    def tidy(entry: str) -> bool:
        job, _, step = entry.rpartition(" / ")
        named = by_job.get(job, set())
        hooks_are_tidy = step in HOOK_STEPS and bool(named) and named <= TIDY_HOOKS
        return entry == MIRROR_TEST or step == FORMAT_STEP or hooks_are_tidy

    return bool(sig) and all(tidy(entry) for entry in sig)


def owned_by_tidy(failure: Failure, direct: frozenset[str]) -> bool:
    """A red default branch of a direct-flow project that only tidy has to answer, for as
    long as `TIDY_GRACE` lasts: past it (`Failure.tidy_lapsed`) it is anyone's."""
    return (
        failure.kind == BRANCH
        and failure.project in direct
        and not failure.tidy_lapsed
        and is_tidy_owned(failure.signature, failure.hooks)
    )


def name_of(failure: Failure) -> str:
    """How a failure is named in a record: `#412`, the branch it sits on, or `origin/main`."""
    if failure.kind == BRANCH:
        return f"origin/{failure.base}"
    if failure.kind == LOCAL:
        return f"origin/{failure.base} ({local_name(failure)})"
    if failure.kind == COMMIT:
        return failure.head
    if failure.kind in (LEDGER, DEPENDABOT):
        return failure.kind
    return f"#{failure.number}"


# The nightly tier's name in a record. `fix_stall.stall_after` reads it back off a wait.
LOCAL_E2E_NAME = "local e2e"


def local_name(failure: Failure) -> str:
    """Which scheduled local tier a `LOCAL` came from, as a record and a tab title name it."""
    if failure.workflow == MEDIUM_TIER:
        return "medium tier"
    if failure.workflow == RUNTIME_HEALTH:
        return "runtime health"
    if failure.workflow == DEPLOY:
        return "deploy"
    return LOCAL_E2E_NAME


def is_dependabot(failure: Failure) -> bool:
    """Dependabot's own red: its runs and alerts, or a PR it opened."""
    return failure.kind == DEPENDABOT or (
        failure.kind == PR and failure.head.startswith(DEPENDABOT_BRANCH)
    )


def is_coverage(failure: Failure) -> bool:
    """What no updater moves (`update_coverage`), and nothing Dependabot failed at."""
    return (
        failure.kind == DEPENDABOT
        and bool(failure.signature)
        and all(e.startswith(COVERAGE_ENTRIES) for e in failure.signature)
    )


# --- the two shapes that never get an agent -------------------------------------------


def is_release(head: str) -> bool:
    return str(head).startswith(RELEASE_PREFIX)


def adoption_tag(head: str, prefixes: Iterable[str]) -> str:
    """The slugified tag an adoption branch carries (`v0-11-21`), or "" for any other.

    `upgrade-project.py` cuts `<prefix>v0-11-21-0917[-2]`; the tag is everything from
    the `v` to the first segment that is not part of a version number.
    """
    for prefix in prefixes:
        if str(head).startswith(prefix):
            rest = str(head)[len(prefix) :]
            found = re.match(r"(v\d+(?:-\d+)*?)(?:-\d{4}(?:-\d+)?)?$", rest)
            return found.group(1) if found else ""
    return ""


def is_adoption(decision: Decision, prefixes: Iterable[str]) -> bool:
    """Any failure under it is an adoption PR."""
    named = tuple(prefixes)
    return any(f.kind == PR and bool(adoption_tag(f.head, named)) for f in decision.failures)


def skip_reason(failure: Failure, latest_tag: str, prefixes: tuple[str, ...]) -> str:
    """Why this failure gets no agent, or "" when it gets one. Four shapes, each said."""
    if failure.unread:
        return (
            "unread: gh answered nothing for the red run's jobs, or would not hand over the "
            "artifacts it uploaded, this pass, which is not a run that names nothing; the "
            "next pass reads it again rather than send one blind"
        )
    on_branch = failure.kind in (PR, COMMIT)
    # Only the newest-tag test is the release's own red. #857 sat red for three days on
    # `ruff format` and a second failing test, which `release-pipeline.gate_verdict`
    # refuses to merge, while this skipped it as by construction: no fixer went, and
    # every consumer's `adopted:` task waited on it (17060e27, c9d428c8, 4426677a).
    if on_branch and is_release(failure.head) and is_release_red(failure.signature):
        return (
            "red by construction: a release PR fails the newest-tag test until the "
            "tag exists, and release-pipeline.py judges that red itself"
        )
    adopts = adoption_tag(failure.head, prefixes) if on_branch else ""
    if adopts and latest_tag and adopts != latest_tag:
        return (
            f"superseded: adopts {adopts} and the newest release is {latest_tag}; "
            "the upgrade sweep closes it on its next pass"
        )
    if failure.kind == BRANCH and is_release_red(failure.signature):
        return (
            "red by construction: the release commit fails the newest-tag test until "
            "its tag exists, and release-pipeline.py judges that itself"
        )
    return ""


# --- the plan -----------------------------------------------------------------------


def plan(
    failures: Iterable[Failure],
    latest_tag: str,
    adoption_prefixes: Iterable[str],
    direct: Iterable[str] = (),
) -> list[Decision]:
    """Every failure placed under exactly one decision, in a stable order.

    `latest_tag` is devkit's newest release as written (`v0.11.21`) or already as a
    branch slug; it is compared to adoption branch names, so it is slugified here.
    Empty means "cannot tell", in which case no adoption PR is called superseded: an
    unknown newest tag must not silently skip every adoption on the machine. `direct`
    names the projects in the direct flow (`delivery.py`), where `_place` differs.
    """
    prefixes = tuple(adoption_prefixes)
    latest = tb.slugify(latest_tag) if latest_tag else ""
    flow = frozenset(direct)
    grouped: dict[tuple[str, ...], list[Failure]] = {}
    decisions: list[Decision] = []
    listed = list(failures)
    # An unread branch is skipped and still red: its PRs stay held behind it. A branch
    # refused over billing is skipped and holds nothing: its PRs are refused alike, and
    # so is one no fixer is coming for because tidy owns it.
    red_bases = {
        (f.project, f.base)
        for f in listed
        if f.kind == BRANCH
        and not is_release_red(f.signature)
        and not is_billing_refused(f.signature)
        and not owned_by_tidy(f, flow)
    }
    for failure in sorted(listed, key=lambda f: (f.kind, f.project, f.number)):
        if why := skip_reason(failure, latest, prefixes):
            decisions.append(Decision(SKIP, why, (failure,)))
        elif placed := _place(failure, red_bases, flow):
            decisions.append(placed)
        else:
            grouped.setdefault(failure.signature, []).append(failure)

    for sig, group in grouped.items():
        projects = sorted({f.project for f in group})
        if folds_upstream(sig, projects):
            decisions.append(
                Decision(
                    UPSTREAM,
                    f"one vendored failure in {len(projects)} projects "
                    f"({', '.join(projects)}); fixing it in devkit once",
                    tuple(group),
                )
            )
            continue
        decisions.extend(Decision(DISPATCH, describe(f), (f,)) for f in group)
    return decisions


def _place(
    failure: Failure, red_bases: set[tuple[str, str]], direct: frozenset[str] = frozenset()
) -> Decision | None:
    """The decision a failure gets on its own, before any grouping; None to group it.

    A conflict is decided first: its gate has no merge ref to run against, GitHub
    cannot update the branch, and the resolver is told nothing about the failures. A
    behind PR is a free update, and goes even against a red base: the update is what
    lands the base's fix on the PR once that fix is in (#379 was red on a pip-audit
    finding master had already fixed, and the session sent at it did nothing but merge
    master in). Anything else against a red base is held: every PR against a red base
    inherits its failure, a nightly runs on the same commit, and a resolver is a session
    whose merge the base's fix may move. The base's fixer goes alone.

    A nightly is read at its base's tip, as a PR is at its head: a run of the workflow
    there that is still going decides, and a red run from before the tip is re-run on it
    before any session goes. ibkr_trader's Nightly was fixed on main an hour after its
    run went red, and the fixer sent at that run spent its session finding out (85219e18).

    A run whose first attempt failed only on jobs that never started a step, or that
    failed in the runner's own setup (`is_runner_side`), is re-run in place, once: that
    is a runner GitHub never handed out or a registry that refused a pull, not code. A second attempt
    the same way is no longer luck, and its fixer goes, told the job never started --
    unless GitHub's annotations say outright that no runner took them (`lost_runs`),
    which is re-run at any attempt. Both come after the hold: a re-run under a red base
    would only come back with the base's red.

    A run GitHub refused to start over billing (`is_billing_refused`) is skipped, naming
    the person's step, before the hold: a re-run is refused the same way, and a fixer
    can only find the annotation.

    In the `direct` flow two of these differ. A resolver is not held by a red base: nothing
    waits on the base being green, and a conflicted PR is the one thing that cannot merge.
    And a red default branch made of nothing but what tidy rewrites (`owned_by_tidy`) is
    skipped for `TIDY_GRACE`: the post-merge job answers it, and a fixer would race that job.
    """
    against_red = (
        failure.kind in (PR, NIGHTLY, LOCAL) and (failure.project, failure.base) in red_bases
    )
    if CONFLICT in failure.signature and (not against_red or failure.project in direct):
        return Decision(RESOLVE, describe(failure), (failure,))
    if owned_by_tidy(failure, direct):
        return Decision(SKIP, tidy_note(failure), (failure,))
    if failure.behind and CONFLICT not in failure.signature:
        why = (
            f"GitHub says conflicting, git merges it with origin/{failure.base} cleanly"
            if failure.merges_clean
            else f"behind origin/{failure.base}"
        )
        return Decision(UPDATE, f"{describe(failure)}; {why}", (failure,))
    if is_billing_refused(failure.signature):
        return Decision(SKIP, billing_note(failure), (failure,))
    if against_red:
        return Decision(HOLD, held_note(failure), (failure,))
    if failure.kind == NIGHTLY and failure.tip_running:
        return Decision(HOLD, tip_note(failure, "a run at the tip is in progress"), (failure,))
    return local_hold(failure) or runner_rerun(failure) or settling_hold(failure)


def settling_hold(failure: Failure) -> Decision | None:
    """The `HOLD` a red PR gets while the session that opened it may still be at it."""
    if not failure.settling:
        return None
    return Decision(HOLD, f"{describe(failure)}; {SETTLING_WHY}", (failure,))


# `land.py` waits for its PR's gate and hands a red one to the session that wrote it, which
# may be on a PC this one cannot see. A fixer sent meanwhile is a second session at one red,
# and there are only a few a day.
SETTLING_WHY = "held: it moved minutes ago, and the session that opened it may still be fixing it"


def local_hold(failure: Failure) -> Decision | None:
    """The `HOLD` a local red gets when what it read is no longer what runs; else None.

    A test tier's red at a commit the tip has moved past waits for the re-test
    (`is_stale_local`); a runtime health red waits for the health run after a deploy that
    came since (`Failure.redeployed`), whose window is the only one about the code now,
    or for the deploy itself while that is red (`Failure.deploy_failed`), or, where it
    names only acceptance checks, for the health run at the tip (`Failure.overtaken`).

    A medium tier red that came back with nobody ever sent at it (`Failure.unsent`) does
    not wait. The re-test already happened and was red, and no fixer's merge can be what
    moved the tip. On a busy day the tip always moves inside a 45-minute run, so held it
    waited for good: devkit's was red five runs in a row on 2026-12-18 with no session sent.
    """
    if failure.workflow == RUNTIME_HEALTH and failure.deploy_failed:
        return Decision(HOLD, deploy_failed_note(failure), (failure,))
    if failure.workflow == RUNTIME_HEALTH and failure.redeployed:
        return Decision(HOLD, redeployed_note(failure), (failure,))
    if failure.workflow == RUNTIME_HEALTH and failure.overtaken:
        return Decision(HOLD, overtaken_note(failure), (failure,))
    if is_stale_local(failure) and (failure.retest_held or not failure.unsent):
        why = failure.retest_held or STALE_LOCAL_WHY
        return Decision(HOLD, tip_note(failure, why), (failure,))
    return None


STALE_LOCAL_WHY = "the next scheduled local run re-tests the tip"
# Why a stale medium-tier red is not re-tested, when the disk floor holds the tier on this
# machine. Fixed text: a stall's detail is its ledger key. A stall that said only
# `STALE_LOCAL_WHY` sent three fixers at the tier's memory floor while every skip was the
# disk's (52d87dcd).
RETEST_HELD_FOR_DISK = (
    "the medium tier here is held for disk and cannot re-test the tip: the fix pass runs "
    "reclaim.py each pass it holds, and files a disk-held finding for what only a person "
    "may free"
)


def is_stale_local(failure: Failure) -> bool:
    """A local end-to-end red at a commit its base has moved past.

    No GitHub run can be dispatched at the tip, so where a stale nightly is re-run the
    stale local run is held until the scheduled job re-tests: the commits between may
    carry the fix -- a fixer's own merged PR always does -- and a session sent at the old
    red would be re-sent every `fix_ledger.RESEND_AFTER` until the next night. An unknown
    tip is not a moved one, so a run whose base git cannot read is still dispatched. The
    medium tier's red inherits this, and re-tests within minutes, not at night.

    A runtime health red (`RUNTIME_HEALTH`) is never stale this way: it is not a test of
    the commit it names but what the installed programs did in use, and only a deploy ends
    its window. Held for a re-test of a tip an unrelated merge moved, tvshell's red waited
    until the next deploy cut the window and nothing was sent (271fa7fc). A deploy since
    the red run does end it, and `_place` holds that one (`Failure.redeployed`). A red of
    acceptance checks alone is a verdict on its commit, and is held (`Failure.overtaken`).
    """
    return (
        failure.kind == LOCAL
        and failure.workflow != RUNTIME_HEALTH
        and failure.tip not in ("", failure.sha)
    )


def runner_rerun(failure: Failure) -> Decision | None:
    """The `RERUN` `_place` gives a failure no code took part in, past its holds; None
    when it is not one."""
    if reruns_at_tip(failure):
        return Decision(RERUN, tip_note(failure, "re-running it there"), (failure,))
    if failure.lost_runs and CONFLICT not in failure.signature:
        # c354f451, 27327483: roguelike's and social-scraper's gates each lost every red
        # job to "not acquired by Runner", and a fixer was sent at a log that did not exist.
        why = "GitHub never gave its red jobs a runner: re-running them"
        return Decision(RERUN, f"{describe(failure)}; {why}", (failure,))
    if reruns_in_place(failure) and failure.attempt == 1:
        return Decision(RERUN, f"{describe(failure)}; {_in_place_note(failure)}", (failure,))
    return None


def billing_note(failure: Failure) -> str:
    """Why a run GitHub refused to start over billing is skipped, and whose step it is."""
    return (
        f"{describe(failure)}; GitHub refused to start its jobs over the account's billing "
        f"-- {harness_triage.PERSON_STEP} {BILLING_STEP}"
    )


def tidy_note(failure: Failure) -> str:
    """Why a default branch red on formatting or the Codex mirror gets no fixer yet."""
    return (
        f"{describe(failure)}; nothing but what tidy rewrites, which runs on every merge: "
        "a fixer goes if it outlasts the grace"
    )


def _in_place_note(failure: Failure) -> str:
    """Why a runner-side failure (`is_runner_side`) is re-run in place rather than fixed."""
    how = (
        "no runner started it" if is_unstarted(failure.signature) else "the runner never set it up"
    )
    return f"{how}, so run {failure.run_id}'s failed jobs are re-run once"


def reruns_at_tip(failure: Failure) -> bool:
    """A nightly's red run predates its base's tip, and its workflow can be run there."""
    return (
        failure.kind == NIGHTLY
        and bool(failure.rerun_file)
        and failure.tip not in ("", failure.sha)
    )


def reruns_in_place(failure: Failure) -> bool:
    """A `RERUN` of this failure re-runs its own run's failed jobs (`gh run rerun
    --failed`) rather than dispatching its workflow at the tip."""
    return bool(failure.run_id) and is_runner_side(failure.signature) and not reruns_at_tip(failure)


def tip_note(failure: Failure, what: str) -> str:
    """A nightly whose red run is not at its base's tip, and what the pass does about it."""
    at = failure.sha[:9] or "an older commit"
    return (
        f"{describe(failure)}; its red run is at {at}, origin/{failure.base} at "
        f"{failure.tip[:9]}: {what}"
    )


def redeployed_note(failure: Failure) -> str:
    """A runtime health red read before this machine installed newer code.

    tvshell's #92 fixed two crash ids and was deployed, and the pass sent a second fixer
    at the red read before that install, which found the check already reading zero
    problems (2e7700f0). The next health run reads only the window the deploy opened.
    """
    return (
        f"{describe(failure)}; its red run is at {failure.sha[:9] or 'an older commit'}, "
        f"and {failure.redeployed[:9]} was deployed cleanly since: the next health run "
        "reads only what happened after that install"
    )


def deploy_failed_note(failure: Failure) -> str:
    """A runtime health red of a project whose last deploy failed on this machine.

    pathswitch's #50 fixed the false alarms and was merged but not installed, since its
    deploy needs an administrator, and a health fixer was sent at the old install's red
    (ea818e7b). The deploy is a red of its own, and its fixer goes first.
    """
    return (
        f"{describe(failure)}; the deploy of {failure.deploy_failed[:9]} failed here, so it "
        "read an older install: the deploy's fixer goes first, and the health run after a "
        "clean deploy judges what merged"
    )


def overtaken_note(failure: Failure) -> str:
    """A runtime health red of acceptance checks alone, which the tip has moved past.

    sports_betting's #187 had merged the fix, and the pass sent a second fixer at the
    verdict on the commit before it (395d7630; `runtime_health.overtaken`).
    """
    return (
        f"{describe(failure)}; its red run is at {failure.sha[:9]}, and it names only "
        f"acceptance checks: the next health run judges them at {failure.overtaken[:9]}"
    )


def held_note(failure: Failure) -> str:
    return (
        f"held: origin/{failure.base} is red in {failure.project}, and its fixer goes "
        "first; re-read once it is green"
    )


def describe(failure: Failure) -> str:
    """The one-line reason a row is red, for the report and the prompt."""
    if failure.kind == LEDGER:
        head = f"{len(failure.signature)} open group(s) on the harness-defect ledger"
    elif failure.kind == DEPENDABOT:
        head = failure.title
    elif failure.kind in (NIGHTLY, BRANCH):
        head = f"{failure.workflow} workflow failing on origin/{failure.base}"
    elif failure.kind == LOCAL:
        head = f"{failure.workflow} failing on origin/{failure.base} on this machine"
    else:
        head = failure.reason or "red"
    if failure.signature:
        shown = ", ".join(failure.signature[:4])
        more = f" (+{len(failure.signature) - 4} more)" if len(failure.signature) > 4 else ""
        return f"{head}: {shown}{more}"
    return f"{head}: no artifact and no failed step named -- read the run at {failure.url}"
