#!/usr/bin/env python3
"""What the gate actually said, fetched once so the agent never has to go looking.

The half of `fix-prs.py`'s planning that talks to GitHub. `fix_plan.py` decides; this
gathers what it decides over: for each red PR, the gate run at its head sha, that run's
failed jobs and its `logs/` artifacts; for each open scheduled-failure issue, the run
the reporter named. The artifacts land on disk so the session opens with the failing
test's own output in its worktree, which is the discovery cost this saves -- a fixer
told only "the gate is red" spends its first turns finding out what red means.

Every function here answers empty on a `gh` that cannot: offline, unauthenticated, a
run whose artifacts expired. The plan then falls back to the failed step names, and a
failure with nothing at all still gets its row -- with the run URL in its note -- rather
than vanishing from a list because the evidence did.

Stdlib plus this repo's modules. Tested in `tests/test_gate_evidence.py`.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import re
import shutil
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "precommit"))
import broken_pr_menu as menu
import fix_plan
import junit_report
import sweep
import task_branch as tb
import utf8_console
from _loader import load_by_path
from branch_facts import branch_tip, clean_merge, is_behind, is_tagged

REPO_ROOT = Path(__file__).resolve().parents[1]

# The reporter that opens a tracker issue per failing scheduled workflow. Hyphenated,
# so loaded by path, and loaded at all for one value: how it titles the issue, which is
# the only way this can tell its issues from anyone else's. Asked of the module rather
# than spelled again here, so the two cannot drift.
reporter = load_by_path(
    "report_workflow_failure", REPO_ROOT / "scripts" / "report-workflow-failure.py"
)

# The workflow file every consumer's gate lives at; `sync-devkit.PR_GATE_FILE` is the
# path, this is the name `gh run list --workflow` filters by. The scan owns it.
GATE_WORKFLOW = menu.GATE_WORKFLOW

# A run GitHub held for approval and never started: no jobs, no logs, no verdict.
UNSTARTED = "action_required"

# How the tracker issue is titled, less the workflow name: `issue_title` is a pure
# function of that name, so asking it about an empty one yields the suffix.
ISSUE_SUFFIX = reporter.issue_title("")

# The run URL in that issue's facts table.
RUN_URL = menu.RUN_URL

RUN_LIST_FIELDS = "databaseId,headSha,conclusion,status,url,workflowName,createdAt"
RUN_VIEW_FIELDS = "jobs,conclusion,headSha,url"
# The job conclusions whose own log `failed_job_logs` reads.
FAILED_JOB = frozenset({"failure", "timed_out"})
# Where `run_evidence` saves the failed jobs' log, beside whatever artifacts came down.
FAILED_LOG = "failed-jobs.log"
ISSUE_FIELDS = "number,title,body,url"

# How many recent runs of the gate to look through for the one at the PR's head sha.
RUN_LIMIT = 10
ISSUE_LIMIT = 50

Gh = Callable[..., object]


def gh_json(result: object) -> object:
    """The parsed stdout of a `gh --json` call, or None for any failure shape."""
    code = getattr(result, "returncode", 1)
    if code != 0:
        return None
    try:
        return json.loads(str(getattr(result, "stdout", "") or ""))
    except ValueError:
        return None


# --- the gate run behind a PR ----------------------------------------------------------


def gate_run(gh: Gh, head: str, sha: str) -> dict:
    """The gate run at `sha` on `head`, or the newest on `head` when `sha` is unknown.

    A run that never started is passed over for one at the same sha that did: carameli
    #527's head held a dispatched gate that failed and, newer, a `pull_request` gate held
    for approval, and the newer one has no job to read evidence from.
    """
    listed = gh_json(
        gh(
            "run",
            "list",
            "--branch",
            head,
            "--workflow",
            GATE_WORKFLOW,
            "--limit",
            str(RUN_LIMIT),
            "--json",
            RUN_LIST_FIELDS,
        )
    )
    if not isinstance(listed, list):
        return {}
    runs = [run for run in listed if isinstance(run, dict)]
    if not sha:
        return runs[0] if runs else {}
    at_sha = [run for run in runs if str(run.get("headSha", "")) == sha]
    started = [run for run in at_sha if str(run.get("conclusion") or "") != UNSTARTED]
    return (started or at_sha or [{}])[0]


def run_jobs(gh: Gh, run_id: str) -> list[dict]:
    """The run's jobs with their steps, for the coarse signature; empty when `gh` cannot say."""
    return read_jobs(gh, run_id) or []


def read_jobs(gh: Gh, run_id: str) -> list[dict] | None:
    """`run_jobs`, but None when `gh` could not say -- which is not a run with no jobs."""
    viewed = gh_json(gh("run", "view", str(run_id), "--json", RUN_VIEW_FIELDS))
    if not isinstance(viewed, dict):
        return None
    jobs = viewed.get("jobs", [])
    return [job for job in jobs if isinstance(job, dict)] if isinstance(jobs, list) else []


def reread(
    gh: Gh, run_ids: list[str], conflicted: bool, texts: list[str]
) -> tuple[tuple[str, ...], bool]:
    """`(signature, unread)` for runs whose evidence named nothing: their jobs asked once
    more, and `unread` when `gh` still answers nothing for one of them.

    `run_evidence` takes a `gh` that failed for a run that said nothing, so a pass whose
    reads all failed sent the failure out blind. carameli's PR Gate run 39800864308 was
    red on `Lint / Lint` with its lint artifact up, and the 15:30 pass on 2026-10-22 read
    it as naming nothing: the empty signature counted a 10-05 session at another blind
    failure as its one attempt, and was escalated as `blind-evidence` with no session
    sent (6a7d386f). Unread, the plan skips it and the next pass reads it again.
    """
    jobs: list[dict] = []
    for run_id in run_ids:
        found = read_jobs(gh, run_id)
        if found is None:
            return fix_plan.signature(conflicted, texts, jobs), not conflicted
        jobs += found
    return fix_plan.signature(conflicted, texts, jobs), False


def run_attempt(gh: Gh, run_id: str, sig: tuple[str, ...]) -> int:
    """The run's attempt when `sig` is jobs none of whose workflow steps ran, which is
    when the plan re-runs it once (`fix_plan.reruns_in_place`); 0 otherwise, or when `gh`
    cannot say.
    """
    if not run_id or not fix_plan.is_runner_side(sig):
        return 0
    viewed = gh_json(gh("run", "view", str(run_id), "--json", "attempt"))
    try:
        return int(viewed.get("attempt", 0) or 0) if isinstance(viewed, dict) else 0
    except (TypeError, ValueError):
        return 0


# Tries at `gh run download` before a failure counts: GitHub answers it HTTP 502 often
# enough that one try sent a fixer out blind (bb6fdcee).
DOWNLOAD_ATTEMPTS = 2
# Written under a run's evidence directory when it uploaded artifacts `gh` would not hand
# over; neither a `.log` nor an `.xml`, so `junit_report` never reads it as evidence.
UNFETCHED = "unfetched.txt"


def download(gh: Gh, run_id: str, dest: Path) -> bool:
    """Whether the run's artifacts are under `dest`. False when the download failed.

    A failed download is a run with nothing uploaded, or one `gh` could not fetch, and
    only the second leaves evidence unread: PR #760's run 43092636831 uploaded
    `test-failures`, `gh` answered HTTP 502 for it and for `--log-failed`, and the
    fixer was told "No artifact came down from the run" with only a job's name to go on
    (bb6fdcee). So a failure is tried again, then the run's listing decides: anything
    uploaded and not expired writes `UNFETCHED`. A listing `gh` cannot give proves
    nothing was missed no more than that something was, and holding on it would also
    hold the runs that upload nothing because no step ever ran, so it holds nothing.
    """
    said = ""
    for _ in range(DOWNLOAD_ATTEMPTS):
        done = gh("run", "download", str(run_id), "-D", str(dest))
        if getattr(done, "returncode", 1) == 0:
            return True
        said = str(getattr(done, "stderr", "") or getattr(done, "stdout", "") or "").strip()
    listed = gh_json(gh("api", f"repos/{{owner}}/{{repo}}/actions/runs/{run_id}/artifacts"))
    uploaded = listed.get("artifacts") if isinstance(listed, dict) else None
    if not isinstance(uploaded, list) or not any(
        isinstance(item, dict) and not item.get("expired") for item in uploaded
    ):
        return False  # nothing to fetch, or nothing known to be missed
    (dest / UNFETCHED).write_text(
        f"gh run download {run_id} failed {DOWNLOAD_ATTEMPTS} times: {said or 'no message'}\n",
        encoding="utf-8",
    )
    return False


def unfetched(where: Path) -> bool:
    """Whether a run read under `where` uploaded artifacts `download` could not fetch."""
    return where.is_dir() and any(where.rglob(UNFETCHED))


def held_unfetched(where: Path, texts: list[str]) -> bool:
    """Whether a failure read under `where` waits for the next pass: evidence was
    uploaded and not fetched, and nothing that did come down names a failing test or
    file. A failure named only by its job would send its fixer out blind."""
    return unfetched(where) and not fix_plan.signature_from_logs(texts)


def settle_unread(
    gh: Gh,
    run_ids: list[str],
    conflicted: bool,
    texts: list[str],
    sig: tuple[str, ...],
    where: Path,
) -> tuple[tuple[str, ...], bool]:
    """`(signature, unread)` once both ways a read comes back short are asked: evidence
    uploaded and not fetched (`held_unfetched`), and runs whose evidence named nothing,
    their jobs asked once more (`reread`). A conflict is read from git, not a run."""
    unread = not conflicted and held_unfetched(where, texts)
    if fix_plan.names_nothing(sig):
        sig, again = reread(gh, run_ids, conflicted, texts)
        unread = unread or again
    return sig, unread


def run_evidence(gh: Gh, run_id: str, dest: Path) -> tuple[list[str], list[dict]]:
    """`(artifact texts, jobs)`: the run's artifacts downloaded under `dest` and read by
    `junit_report`, and its jobs whenever those texts name nothing.

    `dest` is emptied first: an earlier download of a different run in the same slot
    would otherwise hand the plan a signature from the wrong commit. The jobs are asked
    for not merely when nothing came down: an artifact that downloads and says nothing
    -- an empty lint log on a run whose tests failed -- used to stop the failed step
    names being asked for, and the failure went out blind.
    """
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True, exist_ok=True)
    fetched = download(gh, run_id, dest)
    drop_empty(dest)
    texts = junit_report.read_artifacts(dest) if fetched else []
    junit_report.write_readable(dest)  # what the prompt tells the fixer to read first
    jobs: list[dict] | None = None
    named = set(fix_plan.signature_from_logs(texts))
    # A job that uploads nothing (carameli's frontend unit tests) left the fixer with
    # `job / step` and no test id, digging through `--log-failed` itself; read it once
    # here, and keep it beside the artifacts for the fixer. Read even when the artifacts
    # named something: sports_betting #48's lint artifact named two files, its failed
    # Tests job uploaded an empty one, and the prompt never mentioned that job.
    text = _stdout(gh("run", "view", str(run_id), "--log-failed"))
    if not text.strip() and not named:
        jobs = run_jobs(gh, run_id)
        text = failed_job_logs(gh, jobs)
    if text.strip() and (not named or set(fix_plan.signature_from_logs([text])) - named):
        (dest / FAILED_LOG).write_text(text, encoding="utf-8")
        texts.append(text)
    if fix_plan.signature_from_logs(texts):
        return texts, []
    return texts, run_jobs(gh, run_id) if jobs is None else jobs


# What GitHub annotates a job's check run with when no runner ever took the job: the job
# is `cancelled` with zero steps, no log and no artifact. roguelike's gate run 37364441127
# and social-scraper's 37364457089 failed on nothing else, and a fixer went at each.
RUNNER_LOST = re.compile(r"\bwas not acquired by runner\b", re.I)
# What GitHub annotates a job it would not start over the account's billing with: "The
# job was not started because recent account payments have failed or your spending
# limit needs to be increased" -- productivity-tracker's PR Gate run 40962955157 and
# social-scraper's 40962940638, every job `failure` with zero steps.
BILLING_REFUSED = re.compile(
    r"\bnot started because recent account payments have failed\b|\bspending limit needs to be increased\b",
    re.I,
)
# The job conclusions that are not red; anything else -- `cancelled` included -- is.
JOB_PASSED = frozenset({"success", "skipped", "neutral"})


def job_annotations(gh: Gh, job_id: object) -> list[str]:
    """The messages on a job's check run (a job's id is its check run's); empty when
    `gh` cannot say."""
    listed = gh_json(gh("api", f"repos/{{owner}}/{{repo}}/check-runs/{job_id}/annotations"))
    if not isinstance(listed, list):
        return []
    return [str(note.get("message", "")) for note in listed if isinstance(note, dict)]


def runner_lost(gh: Gh, jobs: list[dict]) -> tuple[str, ...]:
    """The red jobs' names when every one of them is a job GitHub never gave a runner:
    no step ran, and its check run says so. () when any red job ran a step, or says
    nothing about its runner -- that red is the code's, and a fixer's to read."""
    return unstarted_for(gh, jobs, RUNNER_LOST)


def billing_refused(gh: Gh, jobs: list[dict]) -> tuple[str, ...]:
    """The red jobs' names when GitHub refused to start every one of them over the
    account's billing (`BILLING_REFUSED`); () otherwise, as `runner_lost` says it."""
    return unstarted_for(gh, jobs, BILLING_REFUSED)


def unstarted_for(gh: Gh, jobs: list[dict], why: re.Pattern[str]) -> tuple[str, ...]:
    """The red jobs' names when every one ran no step and its check run says `why`."""
    red = [job for job in jobs if str(job.get("conclusion", "")).lower() not in JOB_PASSED]
    for job in red:
        if job.get("steps") or not job.get("databaseId"):
            return ()
        if not any(why.search(said) for said in job_annotations(gh, job["databaseId"])):
            return ()
    return tuple(sorted({str(job.get("name", "?")) for job in red}))


def lost_signature(names: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(f"{name} / {fix_plan.NO_RUNNER}" for name in names)


def billing_signature(gh: Gh, sig: tuple[str, ...], jobs: list[dict]) -> tuple[str, ...]:
    """`sig`, or the jobs signed `fix_plan.NO_BILLING` when it is jobs that never started
    a step (`fix_plan.is_unstarted`) and GitHub's billing refused every one of them.
    Asked of no other signature, so a run that names a failure costs no annotation read."""
    names = billing_refused(gh, jobs) if fix_plan.is_unstarted(sig) else ()
    return tuple(f"{name} / {fix_plan.NO_BILLING}" for name in names) or sig


def drop_empty(dest: Path) -> list[str]:
    """Delete every zero-byte file under `dest`, then every directory that leaves empty;
    the deleted files' paths, relative to `dest` and in POSIX form.

    An artifact a passing step uploaded is empty, and a fixer reads it as one that ought
    to name the failure: roguelike #52's gate uploaded the application suite's empty
    `test-failures.log` for a red vendored suite, and its fixer reported that the
    evidence named nothing, though `failed-jobs.log` beside it did (1b01678b).
    """
    if not dest.is_dir():
        return []
    dropped = []
    for path in sorted(dest.rglob("*"), reverse=True):
        if path.is_file() and path.stat().st_size == 0:
            path.unlink()
            dropped.append(path.relative_to(dest).as_posix())
        elif path.is_dir() and not any(path.iterdir()):
            path.rmdir()
    return sorted(dropped)


def _stdout(result: object) -> str:
    """A `gh` call's stdout, or "" when it failed."""
    return str(getattr(result, "stdout", "") or "") if getattr(result, "returncode", 1) == 0 else ""


def failed_job_logs(gh: Gh, jobs: list[dict]) -> str:
    """Each failed job's own log, every line led by `job<TAB><TAB>` as `--log-failed` leads it.

    11b11cc6: `--log-failed` refuses the whole run while any other job in it is still
    going, so a fixer was sent out with "no artifact came down" and its own first two
    fetches refused. The per-job endpoint answers once that job is done; `gh api` refuses
    its runner's colour codes unless told to pass them, and `fix_plan.ANSI` strips them.
    """
    logs: list[str] = []
    for job in jobs:
        if job.get("conclusion") not in FAILED_JOB or not job.get("databaseId"):
            continue
        path = f"repos/{{owner}}/{{repo}}/actions/jobs/{job['databaseId']}/logs"
        text = _stdout(gh("api", "--allow-escape-sequences", path))
        name = str(job.get("name", "")).replace("\t", " ")
        logs.extend(f"{name}\t\t{line}" for line in text.splitlines())
    return "".join(f"{line}\n" for line in logs)


def run_log(gh: Gh, run_id: str) -> str:
    """The run's failed jobs' log, colour codes stripped: `--log-failed`, else each failed
    job's own once `--log-failed` refuses a run still going, which `log` prints for a
    session reading a run by hand (a826d159 met both refusals doing it with `gh`)."""
    text = _stdout(gh("run", "view", str(run_id), "--log-failed"))
    if not text.strip():
        text = failed_job_logs(gh, run_jobs(gh, run_id))
    return fix_plan.ANSI.sub("", text)


# --- scheduled failures ----------------------------------------------------------------


def workflow_from_title(title: str) -> str:
    """`Nightly workflow is failing` -> `Nightly`; "" for a title that is not the reporter's."""
    text = str(title)
    return text[: -len(ISSUE_SUFFIX)] if text.endswith(ISSUE_SUFFIX) else ""


def run_id_from_body(body: str) -> str:
    found = RUN_URL.search(str(body))
    return found.group(1) if found else ""


def nightly_issues(gh: Gh) -> list[dict]:
    """The open tracker issues in one checkout: the reporter's title shape only.

    Empty when `gh` cannot be spawned there, on `broken_pr_menu.broken_prs`'s terms: a
    registered checkout missing from disk raised `NotADirectoryError` here and took
    every other project's evidence down with the collect step (79505f2b).
    """
    try:
        done = gh(
            "issue", "list", "--state", "open", "--limit", str(ISSUE_LIMIT), "--json", ISSUE_FIELDS
        )
    except OSError:
        return []
    listed = gh_json(done)
    if not isinstance(listed, list):
        return []
    return [
        issue
        for issue in listed
        if isinstance(issue, dict) and workflow_from_title(str(issue.get("title", "")))
    ]


# --- the newest release, for the superseded rule ------------------------------------------


def newest_release(devkit: Path) -> str:
    """devkit's newest tag by version order, as written (`v0.11.21`); "" when it cannot say."""
    tags = sweep.git_for(devkit)("tag", "--sort=-v:refname")
    if tags.returncode != 0:
        return ""
    return next((line.strip() for line in tags.stdout.splitlines() if line.strip()), "")


def default_branch_runs(
    gh: Gh,
    base: str,
    workflow: str = GATE_WORKFLOW,
    limit: int = RUN_LIMIT,
    status: str = "",
) -> list[dict]:
    """The newest `limit` runs of `workflow` on `base`, newest first, of `status` alone
    when given; empty when `gh` cannot say."""
    only = ("--status", status) if status else ()
    listed = gh_json(
        gh(
            "run",
            "list",
            "--branch",
            base,
            "--workflow",
            workflow,
            *only,
            "--limit",
            str(limit),
            "--json",
            RUN_LIST_FIELDS,
        )
    )
    if not isinstance(listed, list):
        return []
    return [run for run in listed if isinstance(run, dict)]


# Conclusions that are not verdicts: the run said nothing about the commit. Anything
# else that is not `success` is red.
NO_VERDICT = frozenset({"cancelled", "skipped", "action_required", ""})


def _tip_verdict(runs: list[dict], tip: str) -> tuple[bool | str | None, dict]:
    """What the gate says about `tip`: `(verdict, the red run)`.

    `RUNNING` when the newest run is at the tip and unfinished. Otherwise the newest
    *completed* run decides -- the run for the push that just landed is the one still
    in progress, and its absence of a verdict says nothing about the branch -- and only
    when it is at the tip: a verdict about another commit is no verdict. `True` on
    success, `None` on a conclusion that judged nothing, else `False` with the run.
    """
    newest = runs[0]
    if str(newest.get("headSha", "")) == tip and str(newest.get("status", "")) != "completed":
        return fix_plan.RUNNING, {}
    run = next((r for r in runs if str(r.get("status", "")) == "completed"), {})
    if not run or str(run.get("headSha", "")) != tip:
        return None, {}
    conclusion = str(run.get("conclusion", "")).lower()
    if conclusion == "success":
        return True, {}
    return (None, {}) if conclusion in NO_VERDICT else (False, run)


def red_behind(runs: list[dict]) -> dict:
    """The run that last judged the branch, when it judged it red; {} otherwise.

    What a tip whose gate is still running is known to inherit. At a hundred merges a day
    the tip is nearly always running, so reading the tip alone left a red unfixed for as
    long as merges kept landing on it.
    """
    for run in runs:
        conclusion = str(run.get("conclusion", "")).lower()
        if str(run.get("status", "")) == "completed" and conclusion not in NO_VERDICT:
            return {} if conclusion == "success" else run
    return {}


def last_green(runs: list[dict]) -> str:
    """When the newest run among `runs` that passed was started, ISO; "" when none did.

    A failure on a default branch that has passed since a session was sent at the same
    signature is a new failure, not that session's leftover (`fix_plan.Failure.green_at`).
    """
    for run in runs:
        if str(run.get("conclusion", "")).lower() == "success":
            return str(run.get("createdAt", "") or "")
    return ""


def run_ids_from_rollup(rollup: object) -> tuple[str, ...]:
    """The runs behind a PR's failing checks, off `statusCheckRollup`, deduped in order.

    A check run's `detailsUrl` (a status context's `targetUrl`) names the run and the
    job; the run is what `gh run download` and `gh run view` take.
    """
    found: list[str] = []
    for node in rollup if isinstance(rollup, list) else []:
        if not isinstance(node, dict):
            continue
        verdict = str(node.get("conclusion") or node.get("state") or "").upper()
        if verdict not in ("FAILURE", "ERROR", "TIMED_OUT", "STARTUP_FAILURE"):
            continue
        hit = RUN_URL.search(str(node.get("detailsUrl") or node.get("targetUrl") or ""))
        if hit and hit.group(1) not in found:
            found.append(hit.group(1))
    return tuple(found)


def outside_checks(rollup: object) -> tuple[tuple[str, str], ...]:
    """`(name, url)` for each failing check off `statusCheckRollup` that no GitHub Actions
    run is behind, deduped in order.

    personal-website's `Workers Builds` check is Cloudflare's: its `detailsUrl` is the
    Cloudflare dashboard and its output carries only a build id, so nothing `gh` can
    download exists, and its fixer was told "No artifact came down from the run" with no
    hint that the run was not GitHub's (c5153bba).
    """
    found: list[tuple[str, str]] = []
    for node in rollup if isinstance(rollup, list) else []:
        if not isinstance(node, dict):
            continue
        verdict = str(node.get("conclusion") or node.get("state") or "").upper()
        if verdict not in ("FAILURE", "ERROR", "TIMED_OUT", "STARTUP_FAILURE"):
            continue
        url = str(node.get("detailsUrl") or node.get("targetUrl") or "")
        if RUN_URL.search(url):
            continue
        name = str(node.get("name") or node.get("context") or "?")
        if (name, url) not in found:
            found.append((name, url))
    return tuple(found)


# --- collecting everything red ------------------------------------------------------------


def evidence_root(root: Path) -> Path:
    """Where downloads land before a worktree exists to copy them into: `.evidence` in
    the projects root `root`."""
    return root / ".evidence"


LOCAL_SLOTS = {
    fix_plan.MEDIUM_TIER: "medium-tier",
    fix_plan.RUNTIME_HEALTH: "runtime-health",
    fix_plan.DEPLOY: "deploy",
}


def evidence_slot(failure: fix_plan.Failure) -> str:
    """The directory one failure's evidence lives in: `carameli-pr-412`, `devkit-branch-main`.

    One name per failure, used both under `evidence_root` and under `logs/gate/` when a
    devkit session gets several failures' logs side by side -- two failures of one
    project under a directory named for the project would overwrite each other.
    """
    where = failure.number or tb.slugify(failure.head or failure.base or "?")
    # What runs on this machine shares a kind and a base, and a project can be red in each.
    kind = LOCAL_SLOTS.get(failure.workflow, failure.kind)
    return f"{failure.project}-{kind}-{where}"


# How long after a PR last moved its red is left to the session that opened it. Longer than
# a gate plus a fix, and short enough that a session that left costs the red one pass.
SETTLES_AFTER = _dt.timedelta(minutes=30)


def is_settling(pr: dict, now: _dt.datetime) -> bool:
    """Whether `pr` moved within `SETTLES_AFTER`; a time nobody can read is a no."""
    try:
        moved = _dt.datetime.fromisoformat(str(pr.get("updatedAt") or "").replace("Z", "+00:00"))
        return now - moved < SETTLES_AFTER
    except (TypeError, ValueError):
        return False


def pr_failure(project: str, pr: dict, now: _dt.datetime | None = None) -> fix_plan.Failure:
    return fix_plan.Failure(
        kind=fix_plan.PR,
        project=project,
        number=int(pr.get("number", 0) or 0),
        title=str(pr.get("title", "")),
        url=str(pr.get("url", "")),
        head=str(pr.get("headRefName", "")),
        base=str(pr.get("baseRefName", "") or "main"),
        sha=str(pr.get("headRefOid", "")),
        reason=menu.broken_reason(pr),
        check_runs=run_ids_from_rollup(pr.get("statusCheckRollup")),
        outside_checks=outside_checks(pr.get("statusCheckRollup")),
        settling=is_settling(pr, now or _dt.datetime.now(_dt.UTC)),
    )


def read_pr(project_dir: Path, failure: fix_plan.Failure, root: Path) -> fix_plan.Failure:
    """The PR's gate at its head sha: run, jobs, artifacts, into a signature.

    The gate workflow's run at the sha first; failing that, the runs the rollup names
    behind the failing checks. Three of nine ledger entries once read "no artifact and
    no failed step named" because the failing check belonged to another workflow, and
    each got a session sent blind at a run the rollup had the id of.

    A conflict GitHub reports and git does not is no conflict: the PR is behind, and the
    pass pushes the merge itself (`merges_clean`), so no resolver goes. Checked only when
    GitHub says conflicting, against the same `origin/<base>` `is_behind` reads.

    Where every run read lost its red jobs to a runner GitHub never gave them, the
    failure carries those runs as `lost_runs`, and the plan re-runs them.
    """
    gh = sweep.gh_for(project_dir)
    git = sweep.git_for(project_dir)
    said = fix_plan.CONFLICT in failure.reason
    clean = said and bool(clean_merge(git, failure.base, failure.sha))
    conflicted = said and not clean
    behind = clean or (not conflicted and is_behind(git, failure.base, failure.sha))
    failure = replace(failure, merges_clean=clean)
    run = gate_run(gh, failure.head, failure.sha)
    gate_id = str(run.get("databaseId", "") or "")
    run_ids = [gate_id] if gate_id else list(failure.check_runs)
    if not run_ids:
        return replace(failure, signature=fix_plan.signature(conflicted, [], []), behind=behind)
    where = root / evidence_slot(failure)
    texts, jobs, lost = read_runs(gh, run_ids, where)
    lost = () if conflicted else lost
    sig = lost_signature(lost) if lost else fix_plan.signature(conflicted, texts, jobs)
    sig = billing_signature(gh, sig, jobs)
    sig, unread = settle_unread(gh, run_ids, conflicted, texts, sig, where)
    return replace(
        failure,
        signature=sig,
        unread=unread,
        run_id=run_ids[0],
        evidence=str(where) if texts else "",
        behind=behind,
        lost_runs=tuple(run_ids) if lost else (),
        attempt=run_attempt(gh, run_ids[0], sig),
    )


def read_runs(
    gh: Gh, run_ids: list[str], where: Path
) -> tuple[list[str], list[dict], tuple[str, ...]]:
    """`(texts, jobs, lost)` across `run_ids`, each run's evidence downloaded under `where`
    (in a directory of its own when there are several). `lost` names the red jobs no
    runner took when that is the whole of every run's red, and is () otherwise."""
    texts: list[str] = []
    jobs: list[dict] = []
    lost: list[str] = []
    every_run_lost = True
    for run_id in run_ids:
        dest = where / run_id if len(run_ids) > 1 else where
        found, failed_jobs = run_evidence(gh, run_id, dest)
        texts += found
        jobs += failed_jobs
        names = () if fix_plan.signature_from_logs(found) else runner_lost(gh, failed_jobs)
        every_run_lost = every_run_lost and bool(names)
        lost += names
    return texts, jobs, tuple(sorted(set(lost))) if every_run_lost else ()


def read_default_branch(
    project: str, project_dir: Path, root: Path
) -> tuple[bool | str | None, fix_plan.Failure | None]:
    """`(green, failure)` for the project's own default branch.

    `green` is None when the gate's verdict could not be read -- including when the
    newest completed run is not at the branch's tip, and when the run there was
    cancelled rather than judged. carameli's gate has no `push` trigger, so its "newest
    run on master" was a May run four months behind the tip, and a session was spent
    proving it stale; a verdict that is not about the current commit is no verdict. It
    is `fix_plan.RUNNING` when the run at the tip has not finished: the pass after every
    merge to devkit main used to read that as unreadable and hold every project fixer.
    A running tip over a commit that was judged red is that red (`red_behind`), marked
    `tip_running`: its fixer goes now, and nothing is reverted until the tip has spoken.
    A red run whose only failure is the newest-tag test is a release commit's: green
    once the tag points at that commit (the release workflow accepted it, and the test
    passes on the next push), and a failure the plan skips out loud while the tag does
    not exist yet.
    """
    gh = sweep.gh_for(project_dir)
    git = sweep.git_for(project_dir)
    base = tb.detect_default_branch(git, fallback="main")
    runs = default_branch_runs(gh, base)
    tip = branch_tip(git, base) if runs else ""
    if not tip:
        return None, None
    verdict, run = _tip_verdict(runs, tip)
    running = verdict == fix_plan.RUNNING
    if running:
        run = red_behind(runs)
    if not run:
        return verdict, None
    run_id = str(run.get("databaseId", "") or "")
    failure = fix_plan.Failure(
        kind=fix_plan.BRANCH,
        project=project,
        number=0,
        title=f"{run.get('workflowName') or GATE_WORKFLOW} red on {base}",
        url=str(run.get("url", "")),
        base=base,
        sha=str(run.get("headSha", "")),
        run_id=run_id,
        workflow=str(run.get("workflowName") or GATE_WORKFLOW),
        green_at=last_green(runs),
        tip_running=running,
    )
    where = root / evidence_slot(failure)
    texts, jobs = run_evidence(gh, run_id, where) if run_id else ([], [])
    sig = billing_signature(gh, fix_plan.signature(False, texts, jobs), jobs)
    if fix_plan.is_release_red(sig) and is_tagged(git, failure.sha):
        return True, None
    if lost := runner_lost(gh, jobs):
        return False, replace(failure, signature=lost_signature(lost), lost_runs=(run_id,))
    unread = False
    if run_id:
        sig, unread = settle_unread(gh, [run_id], False, texts, sig, where)
    return False, replace(
        failure,
        signature=sig,
        unread=unread,
        evidence=str(where) if texts else "",
        attempt=run_attempt(gh, run_id, sig),
        hooks=fix_plan.failed_hooks(texts),
    )


def collect_default_branches(
    projects_root: Path, projects: list[str]
) -> dict[str, tuple[bool | str | None, fix_plan.Failure | None]]:
    """Every published checkout's default branch, read the same way a PR's gate is.

    A checkout with no `origin` is left out, not read as unreadable (`published`)."""
    root = evidence_root(projects_root)
    verdicts = {}
    for name in projects:
        project_dir = projects_root / name
        if not project_dir.is_dir() or not published(project_dir):
            continue
        sweep.git_for(project_dir)("fetch", "--quiet", "origin")
        verdicts[name] = read_default_branch(name, project_dir, root)
    return verdicts


def published(project_dir: Path) -> bool:
    """Whether the checkout has an `origin` to hold a gate.

    edb610ce: d2r_relay was generated with `new-project.py --no-remote`, deliberately
    local, and registered all the same. With no GitHub repo its default branch never had
    a verdict, so every pass tried to re-run a gate that cannot exist and filed
    `regate-failed: ... no git remotes found` for a devkit session to chase. A checkout
    with no remote has no gate to read or re-run; publishing it is the owner's choice,
    which `new-project.create_remote` makes, not the fix pass."""
    return sweep.has_origin(project_dir)


def dispatchable_file(project_dir: Path, workflow: str) -> str:
    """The file of the scheduled workflow titled `workflow` when it takes
    `workflow_dispatch`, read off the checkout the way the reporter's sweep reads it;
    "" when none does, which leaves the pass nothing to re-run it with."""
    directory = project_dir / ".github" / "workflows"
    for name, title in reporter.scheduled_workflows(directory):
        text = (directory / name).read_text(encoding="utf-8", errors="replace")
        if title == workflow and "workflow_dispatch" in reporter.workflow_triggers(text):
            return name
    return ""


def run_head(gh: Gh, run_id: str) -> str:
    """The commit a run ran on; "" when `gh` cannot say."""
    viewed = gh_json(gh("run", "view", str(run_id), "--json", "headSha"))
    return str(viewed.get("headSha", "") or "") if isinstance(viewed, dict) else ""


def scheduled_at_tip(project_dir: Path, workflow: str) -> tuple[str, str, list[dict], str]:
    """`(base, file, runs, tip)` for the scheduled workflow titled `workflow`: the default
    branch, the workflow's file when it takes `workflow_dispatch`, its newest runs there,
    and the branch's tip ("" when there are no runs to judge it by)."""
    git = sweep.git_for(project_dir)
    base = tb.detect_default_branch(git, fallback="main")
    file = dispatchable_file(project_dir, workflow)
    runs = default_branch_runs(sweep.gh_for(project_dir), base, file or workflow)
    return base, file, runs, branch_tip(git, base) if runs else ""


def green_at_tip(runs: list[dict], tip: str) -> dict:
    """The run that judged `tip` green, or {} when nothing did: `_tip_verdict`'s True."""
    if not tip or _tip_verdict(runs, tip)[0] is not True:
        return {}
    return next((r for r in runs if str(r.get("status", "")) == "completed"), {})


def read_issue(project: str, project_dir: Path, issue: dict, root: Path) -> fix_plan.Failure | None:
    """One tracker issue, read at its base's tip; None when the workflow is green there.

    The issue names the run that opened it, and a recurrence only comments, so that run
    can be commits behind the tip -- ibkr_trader's Nightly was fixed on main an hour
    before its fixer was sent (85219e18). So the workflow's own runs on the base decide,
    as a default branch's gate does: green at the tip is None (the reporter closes the
    issue on that run), still going there is `tip_running`, red there is the evidence.
    With no verdict at the tip, the issue's run is the evidence and `tip` says where the
    base is, for the plan to re-run it there. `sha` is the evidence's commit, which the
    prompt names: a fixer could not tell the log was older than its tree (41924a97).
    """
    gh = sweep.gh_for(project_dir)
    title = str(issue.get("title", ""))
    base, file, runs, tip = scheduled_at_tip(project_dir, workflow_from_title(title))
    failure = fix_plan.Failure(
        kind=fix_plan.NIGHTLY,
        project=project,
        number=int(issue.get("number", 0) or 0),
        title=title,
        url=str(issue.get("url", "")),
        base=base,
        workflow=workflow_from_title(title),
    )
    verdict, red = _tip_verdict(runs, tip) if tip else (None, {})
    if verdict is True:
        return None
    run_id = str(red.get("databaseId", "") or "") or run_id_from_body(str(issue.get("body", "")))
    failure = replace(
        failure, tip=tip, tip_running=verdict == fix_plan.RUNNING, rerun_file=file, run_id=run_id
    )
    if not run_id or failure.tip_running:
        return failure  # held until the run at the tip is done, so nothing to download
    where = root / evidence_slot(failure)
    texts, jobs = run_evidence(gh, run_id, where)
    sig = fix_plan.signature(False, texts, jobs)
    sig, unread = settle_unread(gh, [run_id], False, texts, sig, where)
    return replace(
        failure,
        signature=sig,
        unread=unread,
        sha=str(red.get("headSha", "") or "") or run_head(gh, run_id),
        evidence=str(where) if texts else "",
        attempt=run_attempt(gh, run_id, sig),
    )


def collect(projects_root: Path, found: dict[str, list[dict]]) -> list[fix_plan.Failure]:
    """Every red PR in `found` and every open tracker issue, each with its evidence.

    `found` is `broken_pr_menu.scan`'s answer, passed in rather than taken here so the
    one scan the CLI already runs is not run twice. Issues are asked about per project
    in `found`, which is the registry.
    """
    root = evidence_root(projects_root)
    failures: list[fix_plan.Failure] = []
    for project, prs in found.items():
        project_dir = projects_root / project
        # One fetch per checkout, so `is_behind` and the tip checks compare against
        # what origin has now rather than whenever this checkout last looked.
        sweep.git_for(project_dir)("fetch", "--quiet", "origin")
        for pr in prs:
            failures.append(read_pr(project_dir, pr_failure(project, pr), root))
        for issue in nightly_issues(sweep.gh_for(project_dir)):
            if nightly := read_issue(project, project_dir, issue, root):
                failures.append(nightly)
    return failures


def place(failure: fix_plan.Failure, tree: Path, subdir: str = "") -> Path | None:
    """Copy the downloaded evidence into the worktree at `logs/gate[/<subdir>]`."""
    if not failure.evidence:
        return None
    source = Path(failure.evidence)
    if not source.is_dir():
        return None
    target = tree / fix_plan.EVIDENCE_DIR / subdir if subdir else tree / fix_plan.EVIDENCE_DIR
    if source.resolve() == target.resolve():
        # A refused commit's evidence is written straight into the worktree the fixer
        # opens in; copying it onto itself would delete it first.
        return target
    shutil.rmtree(target, ignore_errors=True)
    shutil.copytree(source, target)
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    log = sub.add_parser("log", help="print a run's failed jobs' log, even while it runs")
    log.add_argument("run_id")
    log.add_argument("--repo-dir", type=Path, default=Path.cwd(), help="checkout of the repo")
    args = parser.parse_args(argv)
    text = run_log(sweep.gh_for(args.repo_dir), args.run_id)
    if not text.strip():
        print(f"gate_evidence: run {args.run_id} has no failed job with a log yet", file=sys.stderr)
        return 1
    print(text, end="")
    return 0


if __name__ == "__main__":
    utf8_console.pin()
    sys.exit(main())
