"""`scripts/robo_qa.py`: a QA session for what merged, once every tier has passed it."""

from __future__ import annotations

import datetime as _dt
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import acceptance  # noqa: E402 - after the sys.path insert, as every script test
import deploy_merged  # noqa: E402 - after the sys.path insert, as every script test
import e2e_results  # noqa: E402 - after the sys.path insert, as every script test
import fix_backlog  # noqa: E402 - after the sys.path insert, as every script test
import fix_checks  # noqa: E402 - after the sys.path insert, as every script test
import fix_reports  # noqa: E402 - after the sys.path insert, as every script test
import job_claims  # noqa: E402 - after the sys.path insert, as every script test
import qa_state  # noqa: E402 - after the sys.path insert, as every script test
import robo_qa  # noqa: E402 - after the sys.path insert, as every script test
import sweep  # noqa: E402 - after the sys.path insert, as every script test

NOW = _dt.datetime(2026, 12, 12, 12, 0, 0)

# A linear default branch, oldest first: (sha, subject).
HISTORY = [
    ("c0" * 20, "Start (#1)"),
    ("c1" * 20, "Add a volume leveller (#2)"),
    ("c2" * 20, "Tidy: format"),
    ("c3" * 20, "Release v1.2.0 (#3)"),
    ("c4" * 20, "Make the guide load faster (#4)"),
    ("c5" * 20, "Fix the leveller (#5)"),
]
SHA = [sha for sha, _ in HISTORY]
PRS = {
    2: {"number": 2, "title": "Add a volume leveller", "body": "Dialogue as loud as music."},
    3: {"number": 3, "title": "Release v1.2.0", "body": "", "headRefName": "release/v1.2.0"},
    4: {"number": 4, "title": "Make the guide load faster", "body": "Under a second."},
    5: {
        "number": 5,
        "title": "Fix the leveller",
        "body": "Within 2 LU.",
        "headRefName": "agent/qa-tv",
    },
}


QA_EVERY = robo_qa.QA_EVERY


@pytest.fixture(autouse=True)
def no_wait_between_sessions(monkeypatch):
    """The rounds below run back to back; the wait between them has its own test."""
    monkeypatch.setattr(robo_qa, "QA_EVERY", _dt.timedelta(0))


def done(code: int = 0, out: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], code, out, "")


@pytest.mark.parametrize(
    ("touched", "hidden"),
    [
        ("tests/test_a.py\nchecks/x.toml\nREADME.md\n", True),
        ("frontend/src/a.test.ts\n.github/workflows/pr-gate.yml\n", True),
        ("tests/test_a.py\napp.py\n", False),
        ("src/contests/view.py\n", False),
        ("", False),
    ],
)
def test_only_tests_checks_and_prose_are_unseen(touched, hidden):
    repo = Repo()
    repo.touched = touched
    assert robo_qa.unseen(repo.git, SHA[0], SHA[1]) is hidden


class Repo:
    """A fake checkout whose origin/main is `tip`, and its GitHub."""

    def __init__(self, tip: int = 5, runs: list[dict] | None = None, prs: dict | None = None):
        self.tip = tip
        self.runs = runs if runs is not None else []
        self.prs = PRS if prs is None else prs
        self.changed = ""  # what the batch changed under `checks/`
        self.touched = "app.py\n"  # everything it changed

    def git(self, *args: str, **_kw) -> subprocess.CompletedProcess[str]:
        if args[0] == "fetch":
            return done()
        if args[0] == "symbolic-ref":
            return done(0, "refs/remotes/origin/main")
        if args[0] == "rev-parse":
            return done(0, SHA[self.tip])
        if args[0] == "branch":  # asked in the QA session's own tree
            return done(0, "agent/qa-tv\n")
        if args[0] == "merge-base":
            older, newer = SHA.index(args[2]), SHA.index(args[3])
            return done(0 if older <= newer else 1)
        if args[0] == "log":
            since, target = args[-1].split("..")
            lines = HISTORY[SHA.index(since) + 1 : SHA.index(target) + 1]
            return done(0, "\n".join(f"{sha}\t{subject}" for sha, subject in reversed(lines)))
        if args[0] == "diff":
            return done(0, self.changed if "--" in args else self.touched)
        raise AssertionError(args)

    def gh(self, *args: str, **_kw) -> subprocess.CompletedProcess[str]:
        if args[:2] == ("run", "list"):
            return done(0, json.dumps(self.runs))
        if args[:2] == ("pr", "view"):
            pr = self.prs.get(int(args[2]))
            return done(0, json.dumps(pr)) if pr else done(1)
        raise AssertionError(args)


def gate(sha: str, conclusion: str = "success", status: str = "completed") -> dict:
    return {"headSha": sha, "status": status, "conclusion": conclusion}


def passed(root: Path, sha: str, tier=e2e_results.HEALTH, status=e2e_results.PASSED) -> None:
    e2e_results.write(e2e_results.Result("tv", status, sha=sha, base="main"), root, tier)


class Harness:
    """`robo_qa.Seams` over a `Repo`, recording what it launched and notified."""

    def __init__(self, root: Path, repo: Repo, launch_code: int = 0):
        self.root, self.repo = root, repo
        self.launched: list[str] = []
        self.notified: list[tuple[str, str]] = []
        self.now = NOW
        self.code = launch_code
        self.refused = False
        self.devkit: job_claims.Git | None = None  # the checkout claims are pushed from

    def seams(self) -> robo_qa.Seams:
        def launch(_project, _checkout, _base, prompt):
            self.launched.append(prompt)
            return (
                (self.code, "C:/trees/qa-tv", "") if self.code == 0 else (self.code, "", "refused")
            )

        return robo_qa.Seams(
            root=self.root,
            git_for=lambda p: self.devkit if self.devkit and p == self.root else self.repo.git,
            gh_for=lambda _p: self.repo.gh,
            launch=launch,
            notify=lambda title, message: self.notified.append((title, message)),
            now=lambda: self.now,
            login_refused=lambda _root: self.refused,
        )

    def tend(self) -> tuple[qa_state.State, str]:
        state, line = robo_qa.tend("tv", self.root / "tv", self.seams())
        qa_state.save("tv", state, self.root)
        return state, line

    def verdict(
        self, result: str, why: str, at: _dt.datetime | None = None, checks: list[str] | None = None
    ) -> None:
        state = qa_state.load("tv", self.root)
        at = at or self.now
        record: dict[str, object] = {
            "result": result,
            "why": why,
            "target": state.target,
            "at": at.isoformat(),
        }
        if checks is not None:
            record["checks"] = checks
        qa_state.write_verdict("tv", record, self.root)


def start(tmp_path: Path, through: int = 0, **repo) -> Harness:
    harness = Harness(tmp_path, Repo(**repo))
    qa_state.save("tv", qa_state.State(qa_through=SHA[through]), tmp_path)
    return harness


# --- bookkeeping ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("pr", "kind"),
    [
        ({"title": "Tidy: format what merged"}, "tidy"),
        ({"title": "Release v0.11.127"}, "release"),
        ({"title": "anything", "headRefName": "release/v2"}, "release"),
        ({"title": "Adopt devkit v0.11.127"}, "adoption"),
        ({"title": "Bump ruff", "author": {"login": "app/dependabot"}}, "dependabot"),
        ({"title": "Bump ruff", "headRefName": "dependabot/pip/ruff"}, "dependabot"),
        ({"title": "Add a volume leveller"}, ""),
        ({"title": "Fix the release notes page"}, ""),
        ({}, ""),
    ],
)
def test_bookkeeping_is_named_and_every_other_change_is_qad(pr, kind):
    assert robo_qa.bookkeeping(pr) == kind


# --- the green target -------------------------------------------------------------------------


def test_the_target_is_the_oldest_commit_any_tier_has_passed(tmp_path):
    repo = Repo(runs=[gate(SHA[5])])
    passed(tmp_path, SHA[4], e2e_results.E2E)
    passed(tmp_path, SHA[5], e2e_results.HEALTH)
    assert robo_qa.green_target("tv", repo.git, repo.gh, "main", tmp_path) == (SHA[4], "")


def test_a_red_tier_holds_qa_for_its_fixer(tmp_path):
    repo = Repo(runs=[gate(SHA[5])])
    passed(tmp_path, SHA[5], e2e_results.MEDIUM, e2e_results.FAILED)
    target, why = robo_qa.green_target("tv", repo.git, repo.gh, "main", tmp_path)
    assert target == "" and "red" in why


def test_a_red_gate_holds_qa_and_a_run_still_going_is_read_past(tmp_path):
    repo = Repo(runs=[gate(SHA[5], "", "in_progress"), gate(SHA[4], "failure")])
    target, why = robo_qa.green_target("tv", repo.git, repo.gh, "main", tmp_path)
    assert target == "" and "PR Gate is red" in why


def test_a_skipped_tier_does_not_apply_and_the_gate_alone_decides(tmp_path):
    repo = Repo(runs=[gate(SHA[4], "cancelled"), gate(SHA[3])])
    passed(tmp_path, SHA[1], e2e_results.E2E, e2e_results.SKIPPED)
    assert robo_qa.green_target("tv", repo.git, repo.gh, "main", tmp_path) == (SHA[3], "")


def test_nothing_that_judged_the_branch_means_no_target(tmp_path):
    repo = Repo(runs=[])
    target, why = robo_qa.green_target("tv", repo.git, repo.gh, "main", tmp_path)
    assert target == "" and "no test tier" in why


def test_tiers_that_judged_diverging_commits_give_no_target(tmp_path):
    def git(*args, **_kw):
        return done(1)

    target, why = robo_qa.oldest(git, ["a" * 40, "b" * 40])
    assert target == "" and "diverging" in why


# --- what merged ---------------------------------------------------------------------------------


def test_merged_prs_are_read_oldest_first_and_bookkeeping_is_marked(tmp_path):
    repo = Repo()
    prs = robo_qa.merged_prs(repo.git, repo.gh, SHA[0], SHA[5])
    assert [pr["number"] for pr in prs] == [2, 3, 4, 5], "a commit with no (#N) was no PR"
    assert [pr["bookkeeping"] for pr in prs] == ["", "release", "", ""]
    assert prs[0]["sha"] == SHA[1]


def test_a_pr_github_will_not_describe_keeps_its_subject(tmp_path):
    repo = Repo(prs={})
    prs = robo_qa.merged_prs(repo.git, repo.gh, SHA[3], SHA[4])
    assert prs == [
        {"number": 4, "title": "Make the guide load faster (#4)", "sha": SHA[4], "bookkeeping": ""}
    ]


# --- tend --------------------------------------------------------------------------------------


def test_qa_starts_from_the_tip_it_first_sees(tmp_path):
    harness = Harness(tmp_path, Repo(tip=3))
    state, line = harness.tend()
    assert state.qa_through == SHA[3] and "starts" in line
    assert harness.launched == [], "what merged before QA existed was never promised one"


def test_a_change_waits_until_every_tier_has_passed_it(tmp_path):
    harness = start(tmp_path, through=4, runs=[gate(SHA[4])])
    state, line = harness.tend()
    assert state.status == qa_state.IDLE and harness.launched == []
    assert "waits" in line


def test_a_batch_of_bookkeeping_alone_is_qad_by_moving_on(tmp_path):
    harness = start(tmp_path, through=1, tip=3, runs=[gate(SHA[3])])
    state, line = harness.tend()
    assert state.qa_through == SHA[3] and harness.launched == []
    assert "bookkeeping" in line


def test_a_batch_no_user_could_see_is_qad_by_moving_on(tmp_path):
    harness = start(tmp_path, through=3, tip=4, runs=[gate(SHA[4])])
    harness.repo.touched = "checks/guide.toml\ntests/test_guide.py\n"
    state, line = harness.tend()
    assert state.qa_through == SHA[4] and harness.launched == []
    assert "nothing a user could see" in line


def test_a_project_is_qad_once_a_day_over_all_that_merged(tmp_path, monkeypatch):
    monkeypatch.setattr(robo_qa, "QA_EVERY", QA_EVERY)
    harness = start(tmp_path, through=1, tip=4, runs=[gate(SHA[4])])
    harness.tend()
    harness.verdict("pass", "0.4 s")
    harness.tend()
    harness.repo.tip, harness.repo.runs = 5, [gate(SHA[5])]
    harness.now = NOW + _dt.timedelta(hours=20)
    state, line = harness.tend()
    assert len(harness.launched) == 1 and "one a day" in line and state.qa_through == SHA[4]
    harness.now = NOW + _dt.timedelta(hours=25)
    harness.tend()
    assert len(harness.launched) == 2


def test_a_spent_day_holds_the_batch_and_reports_nothing(tmp_path):
    harness = start(tmp_path, through=3, tip=4, runs=[gate(SHA[4])])
    budget = robo_qa.session_budget
    for _ in range(budget.SHARE[budget.QA]):
        budget.record(tmp_path, budget.QA, "other")
    state, line = harness.tend()
    assert harness.launched == [] and budget.HELD in line
    assert state.reports == [] and state.qa_through == SHA[3]


def test_devkit_is_never_qad(tmp_path, monkeypatch):
    monkeypatch.setattr(robo_qa, "dispatches_here", lambda _root: True)
    for name in ("devkit", "tv"):
        (tmp_path / name).mkdir()
    lines = robo_qa.tend_all(tmp_path, ["devkit", "tv"], Harness(tmp_path, Repo()).seams())
    assert len(lines) == 1 and lines[0].startswith("tv:")


def test_a_green_batch_sends_one_qa_session_told_what_each_pr_promised(tmp_path):
    harness = start(tmp_path, through=1, tip=4, runs=[gate(SHA[4])])
    passed(tmp_path, SHA[4])
    state, line = harness.tend()
    assert state.status == qa_state.QA and state.target == SHA[4]
    assert [pr["number"] for pr in state.prs] == [4], "the release is bookkeeping"
    assert state.tree == "C:/trees/qa-tv" and "QA sent" in line
    [prompt] = harness.launched
    assert "Under a second." in prompt and "Make the guide load faster" in prompt
    assert "verdict tv pass" in prompt and "verdict tv fail" in prompt
    assert "checks/<id>.toml" in prompt and "ship-intent" in prompt
    assert "Follows: #N" in prompt, "its fix is grouped under the PRs that failed QA"
    assert "stand-in" in prompt, "real behaviour, on real content"


def test_a_session_that_cannot_start_is_reported_not_retried_silently(tmp_path):
    harness = start(tmp_path, through=3, tip=4, runs=[gate(SHA[4])])
    harness.code = 1
    state, line = harness.tend()
    assert state.status == qa_state.IDLE and "not started" in line
    assert len(state.reports) == 1 and "could not start" in state.reports[0]["why"]
    assert len(harness.notified) == 1
    harness.tend()
    assert len(qa_state.load("tv", tmp_path).reports) == 1, "reported once per cause"


def test_a_pass_qas_the_batch_through_its_commit(tmp_path):
    harness = start(tmp_path, through=3, tip=4, runs=[gate(SHA[4])])
    harness.tend()
    harness.now = NOW + _dt.timedelta(minutes=40)
    harness.verdict("pass", "loaded the guide: 0.4 s")
    state, line = harness.tend()
    assert state.status == qa_state.IDLE and state.qa_through == SHA[4]
    assert state.history[-1]["result"] == "pass" and "passed" in line
    assert harness.notified == []


def test_a_session_still_working_is_left_to_work(tmp_path):
    harness = start(tmp_path, through=3, tip=4, runs=[gate(SHA[4])])
    harness.tend()
    harness.now = NOW + _dt.timedelta(hours=1)
    state, line = harness.tend()
    assert state.status == qa_state.QA and "in progress" in line


def test_a_verdict_from_before_the_dispatch_is_not_this_rounds(tmp_path):
    harness = start(tmp_path, through=3, tip=4, runs=[gate(SHA[4])])
    harness.tend()
    harness.verdict("pass", "stale", at=NOW - _dt.timedelta(days=1))
    state, _ = harness.tend()
    assert state.status == qa_state.QA


def test_no_verdict_by_the_deadline_is_a_failed_round(tmp_path):
    harness = start(tmp_path, through=3, tip=4, runs=[gate(SHA[4])])
    harness.tend()
    harness.now = NOW + robo_qa.QA_DEADLINE
    state, _ = harness.tend()
    assert state.status == qa_state.FIXING and state.round == 1
    assert "no verdict" in state.why


def test_a_fail_waits_for_its_fix_to_pass_every_tier_then_a_new_qa_takes_the_batch(tmp_path):
    harness = start(tmp_path, through=1, tip=4, runs=[gate(SHA[4])])
    harness.tend()
    harness.verdict("fail", "music 5.4 LU over dialogue; expected within 2")
    state, line = harness.tend()
    assert state.status == qa_state.FIXING and state.round == 1 and "its fix" in line
    assert state.qa_through == SHA[1], "a failed batch is not QA'd through"

    harness.repo.tip = 5
    state, line = harness.tend()
    assert state.status == qa_state.FIXING and "its fix" in line, "the fix has not passed yet"

    harness.repo.runs = [gate(SHA[5])]
    state, _ = harness.tend()
    assert state.status == qa_state.QA and state.target == SHA[5]
    assert [pr["number"] for pr in state.prs] == [4, 5], "the batch again, its fix included"
    prompt = harness.launched[-1]
    assert "round 2 of 2" in prompt and "music 5.4 LU over dialogue" in prompt
    assert len(harness.launched) == 2, "a fresh session; the one that fixed never grades it"


def failed_at_4(tmp_path: Path, **pr5) -> Harness:
    """A batch QA failed at SHA[4], and #5 (its fields overridden) green past it."""
    prs = {**PRS, 5: {**PRS[5], **pr5}}
    harness = start(tmp_path, through=1, tip=4, runs=[gate(SHA[4])], prs=prs)
    harness.tend()
    harness.verdict("fail", "music 5.4 LU over dialogue")
    state, _ = harness.tend()
    assert state.fix_branch == "agent/qa-tv"
    harness.repo.tip, harness.repo.runs = 5, [gate(SHA[5])]
    return harness


def test_a_green_commit_without_the_fix_is_not_taken_for_it(tmp_path):
    """90ab81b3: social-scraper's round 2 was sent at a devkit adoption, the only commit
    past the failed one, while the fix was still unshipped, and it used up MAX_ROUNDS."""
    harness = failed_at_4(tmp_path, title="Adopt devkit v1", headRefName="agent/auto/up")
    state, line = harness.tend()
    assert state.status == qa_state.FIXING and "its fix" in line
    assert state.round == 1 and len(harness.launched) == 1


def test_a_fix_from_another_branch_counts_by_its_follows_line(tmp_path):
    harness = failed_at_4(tmp_path, headRefName="agent/fix-tv", body="Why.\n\nFollows: #4\n")
    state, _ = harness.tend()
    assert state.status == qa_state.QA and state.fix_branch == ""
    assert "A fix has merged" in harness.launched[-1]


def test_a_fix_that_never_merges_is_waited_for_a_day_and_the_brief_says_so(tmp_path):
    harness = failed_at_4(tmp_path, headRefName="agent/other")
    harness.now = NOW + robo_qa.FIX_DEADLINE
    state, _ = harness.tend()
    assert state.status == qa_state.QA and state.target == SHA[5]
    prompt = harness.launched[-1]
    assert "A fix has merged" not in prompt and "agent/qa-tv" in prompt


def test_fix_merged_reads_only_prs_past_the_failed_batch():
    state = qa_state.State(prs=[{"number": 4}, {"number": 5}], fix_branch="agent/qa-tv")
    in_batch = {"number": 5, "body": "Follows: #4"}
    assert not robo_qa.fix_merged(state, [in_batch]), "it was there when QA failed"
    assert not robo_qa.fix_merged(state, [{"number": 6, "body": "Follows: #2"}])
    assert robo_qa.fix_merged(state, [{"number": 6, "body": "Follows: #4"}])
    assert robo_qa.fix_merged(state, [{"number": 6, "headRefName": "agent/qa-tv"}])
    unread = replace(state, fix_branch="")
    assert not robo_qa.fix_merged(unread, [{"number": 6, "headRefName": ""}])


def test_fix_awaited_needs_a_branch_and_stops_at_the_deadline():
    state = qa_state.State(
        status=qa_state.FIXING, dispatched=NOW.isoformat(), fix_branch="agent/qa-tv"
    )
    assert robo_qa.fix_awaited(state, NOW)
    assert not robo_qa.fix_awaited(replace(state, status=qa_state.IDLE), NOW)
    assert not robo_qa.fix_awaited(state, NOW + robo_qa.FIX_DEADLINE)
    assert not robo_qa.fix_awaited(replace(state, fix_branch=""), NOW)


def test_fix_branch_believes_only_a_task_branch(tmp_path):
    seams = Harness(tmp_path, Repo()).seams()
    assert robo_qa.fix_branch("C:/trees/qa-tv", seams) == "agent/qa-tv"
    assert robo_qa.fix_branch("", seams) == ""
    above = replace(seams, git_for=lambda _p: lambda *_a, **_k: done(0, "main"))
    assert robo_qa.fix_branch("C:/trees/husk", above) == ""
    gone = replace(seams, git_for=lambda _p: lambda *_a, **_k: done(128, ""))
    assert robo_qa.fix_branch("C:/trees/gone", gone) == ""


def test_a_round_with_no_verdict_waits_for_no_fix_and_claims_none(tmp_path):
    harness = start(tmp_path, through=1, tip=4, runs=[gate(SHA[4])])
    harness.tend()
    harness.now = NOW + robo_qa.QA_DEADLINE
    state, _ = harness.tend()
    assert state.fix_branch == "" and state.why == robo_qa.NO_VERDICT
    harness.repo.tip, harness.repo.runs = 5, [gate(SHA[5])]
    harness.tend()
    assert "round 2 of 2" in harness.launched[-1]
    assert "A fix has merged" not in harness.launched[-1]


def test_a_second_round_that_could_not_start_is_sent_again_on_the_next_fire(tmp_path):
    harness = failed_at_4(tmp_path)
    harness.code = 1
    state, line = harness.tend()
    assert "not started" in line and state.target == SHA[4], "still waiting past the failed commit"
    harness.code = 0
    state, _ = harness.tend()
    assert state.status == qa_state.QA and state.target == SHA[5]


def test_the_second_failed_round_is_reported_on_the_dashboard_and_qa_moves_on(tmp_path):
    harness = start(tmp_path, through=1, tip=4, runs=[gate(SHA[4])])
    harness.tend()
    harness.verdict("fail", "round one")
    harness.tend()
    harness.repo.tip, harness.repo.runs = 5, [gate(SHA[5])]
    harness.now = NOW + _dt.timedelta(hours=2)
    harness.tend()
    harness.now = NOW + _dt.timedelta(hours=3)
    harness.verdict("fail", "still 4.1 LU apart")
    state, line = harness.tend()
    assert state.status == qa_state.IDLE and state.qa_through == SHA[5] and state.round == 0
    assert "reported" in line
    [report] = state.reports
    assert "2 rounds" in report["why"] and "4.1 LU" in report["why"]
    assert [pr["number"] for pr in report["prs"]] == [4, 5]
    [(title, _)] = harness.notified
    assert "#4" in title and "#5" in title
    seen = qa_state.view(tmp_path)
    assert seen["reports"][0]["project"] == "tv"


def test_a_machine_that_does_not_dispatch_sends_no_qa(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(robo_qa, "dispatches_here", lambda root: False)
    (tmp_path / "tv").mkdir()
    harness = start(tmp_path, through=3, tip=4, runs=[gate(SHA[4])])
    assert robo_qa.tend_all(tmp_path, ["tv"], harness.seams()) == []
    assert harness.launched == [] and "no QA sent" in capsys.readouterr().out


def test_tend_all_tends_and_saves_each_project_checked_out_here(tmp_path, monkeypatch):
    monkeypatch.setattr(robo_qa, "dispatches_here", lambda root: True)
    (tmp_path / "tv").mkdir()
    harness = start(tmp_path, through=3, tip=4, runs=[gate(SHA[4])])
    lines = robo_qa.tend_all(tmp_path, ["tv", "absent"], harness.seams())
    assert len(lines) == 1 and qa_state.load("tv", tmp_path).status == qa_state.QA


def test_a_machine_whose_login_is_refused_holds_the_batch_and_spends_no_round(tmp_path):
    """A session sent there dies at its first reply, and its silence is a failed round."""
    harness = start(tmp_path, through=3, tip=4, runs=[gate(SHA[4])])
    harness.refused = True
    state, line = harness.tend()
    assert harness.launched == [] and harness.notified == []
    assert "login is refused" in line
    assert state.status == qa_state.IDLE and state.qa_through == SHA[3] and not state.reports
    harness.refused = False
    assert harness.tend()[0].status == qa_state.QA, "sent once the login works again"


def test_a_machine_dispatches_only_when_its_fix_pass_does(tmp_path, monkeypatch):
    monkeypatch.setattr(robo_qa.project_registry, "setting", lambda *a, **k: "dispatch")
    assert robo_qa.dispatches_here(tmp_path)
    monkeypatch.setattr(robo_qa.project_registry, "setting", lambda *a, **k: "plan")
    assert not robo_qa.dispatches_here(tmp_path)


# --- defer: evidence that does not exist yet ----------------------------------------------------


def deferred(checks: list[str], since: _dt.datetime = NOW, round_: int = 1) -> qa_state.State:
    """A project QA'd through #4, its batch deferred to `checks` at `since`."""
    entry = {
        "target": SHA[4],
        "prs": [{"number": 4, "title": PRS[4]["title"]}],
        "checks": checks,
        "since": since.isoformat(timespec="seconds"),
        "why": "the collector's next run is at 03:00",
        "round": round_,
    }
    return qa_state.State(qa_through=SHA[4], deferred=[entry])


def check_is(root: Path, ident: str, status: str, why: str = "") -> None:
    acceptance.save_state("tv", ident, acceptance.State(status=status, why=why), root)


def test_a_defer_qas_the_batch_through_and_waits_on_its_checks(tmp_path):
    harness = start(tmp_path, through=3, tip=4, runs=[gate(SHA[4])])
    harness.tend()
    harness.verdict("defer", "rows appear after the 03:00 run", checks=["nightly-rows"])
    state, line = harness.tend()
    assert state.status == qa_state.IDLE and state.qa_through == SHA[4] and state.round == 0
    assert "deferred to nightly-rows" in line
    [entry] = state.deferred
    assert entry["target"] == SHA[4] and entry["checks"] == ["nightly-rows"]
    assert [pr["number"] for pr in entry["prs"]] == [4] and entry["round"] == 1
    assert state.history[-1]["result"] == "defer" and harness.notified == []


def test_a_later_batch_is_not_held_behind_a_deferred_one(tmp_path):
    harness = start(tmp_path, through=3, tip=4, runs=[gate(SHA[4])])
    harness.tend()
    harness.verdict("defer", "waits for the 03:00 run", checks=["nightly-rows"])
    harness.tend()
    harness.repo.tip, harness.repo.runs = 5, [gate(SHA[5])]
    state, line = harness.tend()
    assert state.status == qa_state.QA and state.target == SHA[5] and "QA sent" in line
    assert [pr["number"] for pr in state.prs] == [5], "the deferred batch is not QA'd again"
    assert len(state.deferred) == 1, "and still waits on its check"


def test_the_deferred_batch_passes_once_its_check_does_whatever_else_is_out(tmp_path):
    harness = start(tmp_path, through=3, tip=4, runs=[gate(SHA[4])])
    harness.tend()
    harness.verdict("defer", "waits for the 03:00 run", checks=["nightly-rows"])
    harness.tend()
    harness.repo.tip, harness.repo.runs = 5, [gate(SHA[5])]
    harness.tend()
    check_is(tmp_path, "nightly-rows", acceptance.PASSED)
    state, line = harness.tend()
    assert state.deferred == [] and "deferred QA of" in line and "passed" in line
    assert state.status == qa_state.QA and state.target == SHA[5], "the batch out is untouched"
    assert [pr["number"] for pr in state.prs] == [5]
    passes = [h for h in state.history if h["result"] == "pass"]
    assert passes[-1]["target"] == SHA[4] and passes[-1]["prs"] == [4]
    assert harness.notified == []


def test_a_defer_that_names_no_check_is_a_failed_round(tmp_path):
    harness = start(tmp_path, through=3, tip=4, runs=[gate(SHA[4])])
    harness.tend()
    harness.verdict("defer", "later", checks=[])
    state, _ = harness.tend()
    assert state.status == qa_state.FIXING and state.round == 1 and state.deferred == []
    assert "deferred to no check" in state.why


def test_a_check_not_on_this_pc_yet_is_waited_for_then_failed_at_the_arrival_deadline(tmp_path):
    harness = Harness(tmp_path, Repo())
    state, lines = robo_qa.settle("tv", deferred(["nightly-rows"]), harness.seams())
    assert len(state.deferred) == 1 and lines == []
    harness.now = NOW + robo_qa.DEFER_ARRIVAL
    state, [line] = robo_qa.settle("tv", deferred(["nightly-rows"]), harness.seams())
    assert state.deferred == [] and "failed; reported" in line
    assert "never reached this PC's health run" in state.history[-1]["why"]
    assert state.history[-1]["target"] == SHA[4] and state.history[-1]["prs"] == [4]
    [report] = state.reports
    assert report["target"] == SHA[4] and "nightly-rows" in report["why"]
    [(title, _)] = harness.notified
    assert "#4" in title


def test_check_outcome_reads_each_state_of_one_check(tmp_path):
    harness = Harness(tmp_path, Repo())

    def outcome():
        return robo_qa.check_outcome("tv", "rows", NOW, harness.seams())

    assert outcome() == ("", "rows not on origin yet")
    harness.now = NOW + robo_qa.DEFER_ARRIVAL
    assert outcome()[0] == robo_qa.FAIL and "never reached" in outcome()[1]
    check_is(tmp_path, "rows", acceptance.CHECKING)
    assert outcome() == ("", f"rows {acceptance.CHECKING}")
    check_is(tmp_path, "rows", acceptance.PASSED)
    assert outcome() == (robo_qa.PASS, "rows passed")
    check_is(tmp_path, "rows", acceptance.REPORTED, "still 5 LU apart")
    assert outcome() == (
        robo_qa.FAIL,
        "checks/rows.toml failed 2 times: still 5 LU apart",
    )


@pytest.mark.parametrize("status", [acceptance.PENDING, acceptance.CHECKING, acceptance.FAILED])
def test_a_check_still_being_judged_or_fixed_keeps_the_batch_waiting(tmp_path, status):
    harness = Harness(tmp_path, Repo())
    harness.now = NOW + robo_qa.DEFER_ARRIVAL * 3
    check_is(tmp_path, "nightly-rows", status)
    state, lines = robo_qa.settle("tv", deferred(["nightly-rows"]), harness.seams())
    assert len(state.deferred) == 1 and lines == [] and harness.notified == []


def test_a_check_waiting_for_the_owners_case_keeps_the_batch_until_the_deadline(tmp_path):
    harness = Harness(tmp_path, Repo())
    check_is(tmp_path, "nightly-rows", acceptance.WAITING)
    state, _ = robo_qa.settle("tv", deferred(["nightly-rows"]), harness.seams())
    assert len(state.deferred) == 1
    harness.now = NOW + robo_qa.DEFER_DEADLINE
    state, [line] = robo_qa.settle("tv", deferred(["nightly-rows"]), harness.seams())
    assert state.deferred == [] and "reported" in line
    assert (
        "no verdict in" in state.reports[0]["why"]
        and "nightly-rows waiting" in state.reports[0]["why"]
    )


def test_every_check_must_pass_before_the_batch_does(tmp_path):
    harness = Harness(tmp_path, Repo())
    check_is(tmp_path, "rows", acceptance.PASSED)
    check_is(tmp_path, "latency", acceptance.CHECKING)
    state, _ = robo_qa.settle("tv", deferred(["rows", "latency"]), harness.seams())
    assert len(state.deferred) == 1, "one check has not said"
    check_is(tmp_path, "latency", acceptance.PASSED)
    state, [line] = robo_qa.settle("tv", deferred(["rows", "latency"], round_=2), harness.seams())
    assert state.deferred == [] and "passed" in line
    last = state.history[-1]
    assert last["result"] == "pass" and last["round"] == 2 and "rows passed" in last["why"]
    assert state.reports == [] and harness.notified == []


def test_a_check_that_failed_twice_fails_the_batch_and_reports_it(tmp_path):
    harness = Harness(tmp_path, Repo())
    check_is(tmp_path, "rows", acceptance.PASSED)
    check_is(tmp_path, "latency", acceptance.REPORTED, "still 4.1 s")
    state, [line] = robo_qa.settle("tv", deferred(["rows", "latency"]), harness.seams())
    assert state.deferred == [] and "failed; reported" in line
    assert "latency.toml failed 2 times: still 4.1 s" in state.reports[0]["why"]
    assert state.history[-1]["result"] == "fail"


def test_check_outcome_reads_each_state_and_a_check_that_never_arrived(tmp_path):
    harness = Harness(tmp_path, Repo())
    harness.now = NOW
    outcome = robo_qa.check_outcome
    assert outcome("tv", "rows", NOW, harness.seams()) == ("", "rows not on origin yet")
    late = NOW - robo_qa.DEFER_ARRIVAL
    result, why = outcome("tv", "rows", late, harness.seams())
    assert result == robo_qa.FAIL and "never reached" in why
    check_is(tmp_path, "rows", acceptance.PASSED)
    assert outcome("tv", "rows", NOW, harness.seams()) == (robo_qa.PASS, "rows passed")
    check_is(tmp_path, "rows", acceptance.REPORTED, "still 4.1 s")
    assert outcome("tv", "rows", NOW, harness.seams())[0] == robo_qa.FAIL
    check_is(tmp_path, "rows", acceptance.CHECKING)
    assert outcome("tv", "rows", NOW, harness.seams())[0] == ""


def test_settle_leaves_the_batch_out_and_its_target_alone(tmp_path):
    harness = Harness(tmp_path, Repo())
    check_is(tmp_path, "rows", acceptance.REPORTED, "none")
    out = replace(deferred(["rows"]), status=qa_state.QA, target=SHA[5], prs=[{"number": 5}])
    state, _ = robo_qa.settle("tv", out, harness.seams())
    assert (state.status, state.target, state.prs) == (qa_state.QA, SHA[5], [{"number": 5}])


def test_the_brief_offers_a_defer_for_evidence_that_does_not_exist_yet(tmp_path):
    prompt = robo_qa.brief("tv", SHA[4], [PRS[4]], qa_state.State(), tmp_path)
    assert "verdict tv defer --check <id>" in prompt
    assert "Defer only for evidence that does not" in prompt
    assert "`case`" in prompt and "new <id>" in prompt


def test_the_brief_says_how_to_wait_for_what_shows_within_minutes(tmp_path):
    """A QA session waited for a dashboard's next survey round in a foreground
    `until ... sleep 10` loop (ledger 899b25e7): the brief sent it to exercise live
    behaviour and never said how to wait for some of it."""
    prompt = robo_qa.brief("tv", SHA[4], [PRS[4]], qa_state.State(), tmp_path)
    assert "run_in_background" in prompt
    assert "|| [ $SECONDS -gt" in prompt
    assert "never in a foreground" in prompt


def test_the_brief_says_a_background_command_wakes_the_session_itself(tmp_path):
    """e6ab6b5a: a QA session backgrounded a probe, then polled that task's output file
    in a foreground `until grep ... sleep 10` loop instead of ending its turn."""
    prompt = robo_qa.brief("tv", SHA[4], [PRS[4]], qa_state.State(), tmp_path)
    assert "never poll its output file" in prompt


def test_the_brief_says_how_to_wait_for_a_file_its_own_background_run_writes(tmp_path):
    """9f95d27f: a QA session backgrounded its drive script, then waited in a foreground
    `until [ -f logs/qa/ctrl/tabs.json ] ... sleep 2` loop for a file that script writes
    as it goes. The brief named a dashboard's refresh and a finished command, not a file
    a command still running writes partway through."""
    prompt = robo_qa.brief("tv", SHA[4], [PRS[4]], qa_state.State(), tmp_path)
    flat = " ".join(prompt.split())
    assert "a file your own background command writes as it runs" in flat
    assert "`Monitor`" in flat


def test_the_brief_keeps_the_suites_that_already_passed_off_the_session(tmp_path):
    """1c3d4074: a QA of skinamp's move to Python 3.14 ran `scripts/e2e.py --ci` and then
    `pytest tests` whole, on the commit every tier had just passed. The brief said the
    tiers were green and that fixer.md's tests were the session's, and never that running
    them again was not."""
    prompt = robo_qa.brief("tv", SHA[4], [PRS[4]], qa_state.State(), tmp_path)
    flat = " ".join(prompt.split())
    assert "do not run a whole suite or an end-to-end tier again" in flat
    assert "run that test file alone" in flat


def test_the_brief_asks_whether_the_owner_is_there_before_a_step_they_would_notice(tmp_path):
    """dd1fdc5a: a QA session read three minutes without keyboard or mouse as nobody there,
    and launched a game at an owner who was on a controller at the TV."""
    prompt = robo_qa.brief("tv", SHA[4], [PRS[4]], qa_state.State(), robo_qa.REPO_ROOT)
    flat = " ".join(prompt.split())
    tool = robo_qa.REPO_ROOT / "scripts" / "owner_presence.py"
    assert tool.is_file()
    assert " ".join(robo_qa.owner_rule(robo_qa.sweep.console_python()).split()) in flat
    assert f'"{tool}" --wait-minutes 120 with run_in_background' in flat
    assert "on a controller or watching the TV" in flat
    assert "defer what they left unproven as step 5 says" in flat
    assert "disturbing an owner step 2's wait found at the PC, defer it" in flat
    assert robo_qa.QA_DEADLINE.total_seconds() > 2 * 120 * 60, "the wait leaves time to QA"


def test_the_brief_leaves_no_promise_an_outside_tool_cannot_keep_to_the_owner(tmp_path):
    """a5e7ce0d: a QA session found that no Dependabot setting keeps a promise a fixer had
    written, recommended an answer, and stopped under "The owner's decision"."""
    prompt = robo_qa.brief("tv", SHA[4], [PRS[4]], qa_state.State(), tmp_path)
    flat = " ".join(prompt.split())
    assert "no setting of an outside tool can keep is a choice, and yours" in flat
    assert "The owner's own words you never reword" in flat


def test_check_refusal_holds_a_defer_to_new_written_checks(tmp_path):
    tree = tmp_path / "tree"
    (tree / "checks").mkdir(parents=True)
    (tree / "checks" / "rows.toml").write_text("", encoding="utf-8")
    refuse = robo_qa.check_refusal
    assert refuse("tv", "pass", [], str(tree), tmp_path) == ""
    assert "goes with defer" in refuse("tv", "pass", ["rows"], str(tree), tmp_path)
    assert "needs --check" in refuse("tv", "defer", [], str(tree), tmp_path)
    assert "not a check id" in refuse("tv", "defer", ["Rows!"], str(tree), tmp_path)
    assert "write it first" in refuse("tv", "defer", ["latency"], str(tree), tmp_path)
    assert refuse("tv", "defer", ["rows"], str(tree), tmp_path) == ""
    assert refuse("tv", "defer", ["latency"], "", tmp_path) == "", "no tree known: not asked"
    check_is(tmp_path, "rows", acceptance.PASSED)
    assert "give the check a new id" in refuse("tv", "defer", ["rows"], str(tree), tmp_path)


def test_cmd_verdict_records_a_defer_with_its_checks(tmp_path, monkeypatch, capsys):
    _state_files_in(tmp_path, monkeypatch)
    monkeypatch.setattr(robo_qa.check_refusal, "__defaults__", (tmp_path,))
    tree = tmp_path / "tree"
    (tree / "checks").mkdir(parents=True)
    for name in ("rows", "latency"):
        (tree / "checks" / f"{name}.toml").write_text("", encoding="utf-8")
    out = qa_state.State(status=qa_state.QA, target=SHA[4], tree=str(tree))
    qa_state.save("tv", out, tmp_path)
    argv = ["verdict", "tv", "defer", "--why", "03:00", "--check", "rows", "--check", "latency"]
    assert robo_qa.main([*argv, "--check", "rows"]) == 0
    verdict = qa_state.read_verdict("tv", tmp_path)
    assert verdict["result"] == "defer" and verdict["checks"] == ["rows", "latency"]
    assert robo_qa.main(["verdict", "tv", "defer", "--why", "03:00"]) == 2
    assert "needs --check" in capsys.readouterr().err


def test_cmd_list_prints_each_deferred_batch(tmp_path, monkeypatch, capsys):
    _state_files_in(tmp_path, monkeypatch)
    qa_state.save("tv", deferred(["rows"]), tmp_path)
    assert robo_qa.cmd_list(robo_qa.build_parser().parse_args(["list"])) == 0
    assert f"deferred {SHA[4][:12]} (#4) to rows" in capsys.readouterr().out


# --- the CLI --------------------------------------------------------------------------------------


def test_the_verdict_command_records_for_the_qa_that_is_out(tmp_path, monkeypatch):
    monkeypatch.setattr(qa_state, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(qa_state.load, "__defaults__", (tmp_path,))
    monkeypatch.setattr(qa_state.write_verdict, "__defaults__", (tmp_path,))
    assert robo_qa.main(["verdict", "tv", "pass", "--why", "x"]) == 2, "no QA is out"
    qa_state.save("tv", qa_state.State(status=qa_state.QA, target=SHA[4]), tmp_path)
    assert robo_qa.main(["verdict", "tv", "fail", "--why", " "]) == 2, "a reason is required"
    assert robo_qa.main(["verdict", "tv", "fail", "--why", "4.1 LU apart"]) == 0
    verdict = qa_state.read_verdict("tv", tmp_path)
    assert verdict["result"] == "fail" and verdict["target"] == SHA[4]


def test_dismiss_clears_the_reports_and_keeps_the_rest(tmp_path, monkeypatch):
    monkeypatch.setattr(qa_state.load, "__defaults__", (tmp_path,))
    monkeypatch.setattr(qa_state.save, "__defaults__", (tmp_path,))
    state = qa_state.State(qa_through=SHA[2], reports=[{"why": "x", "at": "t"}])
    qa_state.save("tv", state, tmp_path)
    assert robo_qa.main(["dismiss", "tv"]) == 0
    assert qa_state.load("tv", tmp_path) == replace(state, reports=[])


def _state_files_in(tmp_path: Path, monkeypatch) -> None:
    """Point every `qa_state` default root at `tmp_path`, as the CLI reads them."""
    for fn in (qa_state.load, qa_state.save, qa_state.write_verdict, qa_state.read_verdict):
        monkeypatch.setattr(fn, "__defaults__", (tmp_path,))
    monkeypatch.setattr(qa_state.view, "__defaults__", (tmp_path, None))


def test_the_parser_takes_the_three_commands_and_refuses_another_result():
    parser = robo_qa.build_parser()
    args = parser.parse_args(["verdict", "tv", "fail", "--why", "x"])
    assert (args.command, args.project, args.result, args.why) == ("verdict", "tv", "fail", "x")
    assert parser.parse_args(["list"]).command == "list"
    assert parser.parse_args(["dismiss", "tv"]).project == "tv"
    with pytest.raises(SystemExit):
        parser.parse_args(["verdict", "tv", "maybe", "--why", "x"])
    with pytest.raises(SystemExit):
        parser.parse_args(["verdict", "tv", "pass"])
    assert set(robo_qa.COMMANDS) == {"verdict", "list", "dismiss"}


def test_cmd_verdict_stamps_the_target_that_is_out(tmp_path, monkeypatch, capsys):
    _state_files_in(tmp_path, monkeypatch)
    args = robo_qa.build_parser().parse_args(["verdict", "tv", "pass", "--why", " saw it "])
    assert robo_qa.cmd_verdict(args) == 2 and "no QA of tv is out" in capsys.readouterr().err
    qa_state.save("tv", qa_state.State(status=qa_state.QA, target=SHA[3]), tmp_path)
    assert robo_qa.cmd_verdict(args) == 0
    verdict = qa_state.read_verdict("tv", tmp_path)
    assert verdict["why"] == "saw it" and verdict["target"] == SHA[3] and verdict["at"]


def test_cmd_list_prints_a_row_per_project_and_each_report(tmp_path, monkeypatch, capsys):
    _state_files_in(tmp_path, monkeypatch)
    state = qa_state.State(qa_through=SHA[2], reports=[{"at": "t", "why": "still 4.1 LU"}])
    qa_state.save("tv", state, tmp_path)
    assert robo_qa.cmd_list(robo_qa.build_parser().parse_args(["list"])) == 0
    out = capsys.readouterr().out
    assert f"tv: idle (QA'd through {SHA[2][:12]})" in out
    assert "REPORT tv t: still 4.1 LU" in out


def test_cmd_dismiss_says_how_many_it_cleared(tmp_path, monkeypatch, capsys):
    _state_files_in(tmp_path, monkeypatch)
    qa_state.save("tv", qa_state.State(reports=[{"why": "a"}, {"why": "b"}]), tmp_path)
    assert robo_qa.cmd_dismiss(robo_qa.build_parser().parse_args(["dismiss", "tv"])) == 0
    assert "2 report(s) dismissed" in capsys.readouterr().out
    assert qa_state.load("tv", tmp_path).reports == []


def test_tier_shas_skips_a_skipped_tier_and_a_red_one_holds_qa(tmp_path):
    assert robo_qa.tier_shas("tv", tmp_path) == ([], ""), "no tier has a result here"
    passed(tmp_path, SHA[3], e2e_results.E2E)
    passed(tmp_path, SHA[1], e2e_results.MEDIUM, e2e_results.SKIPPED)
    passed(tmp_path, SHA[4], e2e_results.HEALTH)
    assert robo_qa.tier_shas("tv", tmp_path) == ([SHA[3], SHA[4]], "")
    passed(tmp_path, SHA[4], e2e_results.HEALTH, e2e_results.FAILED)
    shas, why = robo_qa.tier_shas("tv", tmp_path)
    assert shas == [] and SHA[4][:9] in why and "red" in why


def test_a_red_deploy_holds_qa_and_a_green_one_caps_it_at_what_is_installed(tmp_path):
    """26344b11: QA was told the deploy had run while every deploy since had failed."""
    passed(tmp_path, SHA[4], e2e_results.E2E)
    deploy_merged.write(
        deploy_merged.Deployed("tv", SHA[3], deploy_merged.PASSED, "t"), "", tmp_path
    )
    assert robo_qa.tier_shas("tv", tmp_path) == ([SHA[4], SHA[3]], "")
    red = deploy_merged.Deployed("tv", SHA[4], deploy_merged.FAILED, "t", "exit 1")
    deploy_merged.write(red, "", tmp_path)
    shas, why = robo_qa.tier_shas("tv", tmp_path)
    assert shas == [] and why == f"the deploy is red at {SHA[4][:9]}"


def test_gate_sha_reads_the_newest_run_with_a_verdict(tmp_path):
    assert robo_qa.gate_sha(Repo(runs=[]).gh, "main") == ("", ""), "no gate to wait for"
    going = Repo(runs=[gate(SHA[5], "", "in_progress")])
    assert robo_qa.gate_sha(going.gh, "main") == ("", "no PR Gate run has judged the branch yet")
    green = Repo(runs=[gate(SHA[5], "", "queued"), gate(SHA[4]), gate(SHA[3], "failure")])
    assert robo_qa.gate_sha(green.gh, "main") == (SHA[4], "")


def test_is_ancestor_needs_no_git_for_one_commit_and_asks_it_otherwise():
    def git(*_args, **_kw):
        raise AssertionError("a commit is its own ancestor; git was not needed")

    assert robo_qa.is_ancestor(git, SHA[2], SHA[2])
    repo = Repo()
    assert robo_qa.is_ancestor(repo.git, SHA[1], SHA[4])
    assert not robo_qa.is_ancestor(repo.git, SHA[4], SHA[1])


def test_brief_cuts_a_long_description_and_says_when_one_is_missing(tmp_path):
    prs = [
        {"number": 7, "title": "Long", "body": "x" * (robo_qa.BODY_LIMIT + 50)},
        {"number": 8, "title": "Bare", "body": None},
    ]
    prompt = robo_qa.brief("tv", SHA[4], prs, qa_state.State(), tmp_path)
    assert "x" * robo_qa.BODY_LIMIT in prompt and "x" * (robo_qa.BODY_LIMIT + 1) not in prompt
    assert "### #8 Bare" in prompt and "(no description)" in prompt
    assert "This is round" not in prompt, "a first round says nothing of rounds"
    assert str(tmp_path / "scripts" / "robo_qa.py") in prompt


def test_report_reaches_the_phone_once_per_cause(tmp_path):
    harness = Harness(tmp_path, Repo())
    state = qa_state.State(target=SHA[4], prs=[{"number": 4}, {"number": 5}])
    once = robo_qa.report("tv", state, "4.1 LU apart", harness.seams())
    assert robo_qa.report("tv", once, "4.1 LU apart", harness.seams()) is once
    [(title, message)] = harness.notified
    assert "#4, #5" in title and message == "4.1 LU apart"
    [entry] = once.reports
    assert entry["target"] == SHA[4] and entry["at"] == NOW.isoformat(timespec="seconds")
    robo_qa.report("tv", once, "another cause", harness.seams())
    assert len(harness.notified) == 2


def test_conclude_waits_reads_a_pass_and_counts_a_fail(tmp_path):
    harness = Harness(tmp_path, Repo())
    out = qa_state.State(status=qa_state.QA, target=SHA[4], dispatched=NOW.isoformat())
    state, line = robo_qa.conclude("tv", out, harness.seams())
    assert state == out and "in progress" in line
    qa_state.save("tv", out, tmp_path)
    harness.verdict("fail", "music 5.4 LU over dialogue")
    state, line = robo_qa.conclude("tv", out, harness.seams())
    assert state.status == qa_state.FIXING and state.round == 1 and state.tree == ""
    assert state.history[-1]["result"] == "fail" and "its fix" in line
    harness.verdict("pass", "within 2 LU")
    state, line = robo_qa.conclude("tv", out, harness.seams())
    assert state.status == qa_state.IDLE and state.qa_through == SHA[4] and "passed" in line


def test_dispatch_sends_one_session_and_reports_a_refused_launch(tmp_path):
    harness = Harness(tmp_path, Repo())
    stale = qa_state.write_verdict("tv", {"result": "pass"}, tmp_path)
    batch = robo_qa.Batch(SHA[4], [{**PRS[4], "sha": SHA[4], "bookkeeping": ""}])
    state, line = robo_qa.dispatch("tv", tmp_path, "main", batch, qa_state.State(), harness.seams())
    assert not stale.exists(), "a verdict from an earlier round is not this one's"
    assert state.status == qa_state.QA and state.target == SHA[4] and "QA sent" in line
    assert state.prs == [{"number": 4, "title": PRS[4]["title"], "url": None, "sha": SHA[4]}]
    assert state.dispatched == NOW.isoformat(timespec="seconds")
    harness.code = 1
    state, line = robo_qa.dispatch("tv", tmp_path, "main", batch, qa_state.State(), harness.seams())
    assert state.status == qa_state.IDLE and "not started -- refused" in line
    assert "could not start: refused" in state.reports[0]["why"]


def test_open_session_starts_nothing_from_an_elevated_token(tmp_path, monkeypatch):
    import agent_tabs
    import fix_trees

    monkeypatch.setattr(agent_tabs, "is_elevated", lambda: True)
    monkeypatch.setattr(fix_trees, "cut_fresh_tree", lambda *_a: pytest.fail("a tree was cut"))
    assert robo_qa.open_session("tv", tmp_path, "main", "p") == (1, "", agent_tabs.ELEVATED)


def test_open_session_leaves_nothing_when_no_tree_can_be_cut(tmp_path, monkeypatch):
    import agent_tabs
    import fix_trees

    monkeypatch.setattr(agent_tabs, "is_elevated", lambda: False)
    monkeypatch.setattr(fix_reports, "trust", lambda _c: True)
    monkeypatch.setattr(fix_trees, "cut_fresh_tree", lambda _c, name, _b: (None, name))
    code, tree, said = robo_qa.open_session("tv", tmp_path, "main", "p")
    assert (code, tree) == (1, "") and "could not cut" in said and "off origin/main" in said


def test_open_session_trusts_the_checkout_before_it_launches(tmp_path, monkeypatch):
    """alex-pc, 2026-12-19: personal-website's QA was refused "Workspace not trusted" on
    every fire, in a fresh tree under a checkout nothing here had trusted."""
    import agent_tabs
    import fix_trees

    asked = []
    monkeypatch.setattr(agent_tabs, "is_elevated", lambda: False)
    monkeypatch.setattr(fix_reports, "trust", lambda c: asked.append(c) or True)
    monkeypatch.setattr(fix_trees, "cut_fresh_tree", lambda _c, name, _b: (None, name))
    robo_qa.open_session("tv", tmp_path, "main", "p")
    assert asked == [tmp_path]


def test_open_session_cuts_nothing_in_a_checkout_it_cannot_trust(tmp_path, monkeypatch):
    import agent_tabs
    import fix_trees

    monkeypatch.setattr(agent_tabs, "is_elevated", lambda: False)
    monkeypatch.setattr(fix_reports, "trust", lambda _c: False)
    monkeypatch.setattr(fix_trees, "cut_fresh_tree", lambda *_a: pytest.fail("a tree was cut"))
    code, tree, said = robo_qa.open_session("tv", tmp_path, "main", "p")
    assert (code, tree) == (1, "") and "does not trust" in said


# --- the checks a QA session holds ------------------------------------------------------------

LEVELS = fix_checks.claim_of("tv", "levels")


def holding(harness: Harness, monkeypatch) -> job_claims.Git:
    """`harness` on pc-a, its batch changing `checks/levels.toml`, its devkit checkout and
    the one returned, pc-b's, real clones of one origin: a claim is what git does."""
    monkeypatch.setenv(job_claims.harness_events.HOST_ENV, "pc-a")
    remote = harness.root / "devkit.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    gits = []
    for host in ("pc-a", "pc-b"):
        tree = harness.root / host
        subprocess.run(["git", "init", "-q", str(tree)], check=True)
        gits.append(sweep.git_for(tree))
        gits[-1]("remote", "add", "origin", remote.as_posix())
    harness.devkit, peer = gits
    harness.repo.changed = "checks/levels.toml\nchecks/levels.py\n"
    return peer


def holders(git: job_claims.Git, host: str = "pc-b") -> dict[str, str]:
    return fix_backlog.peer_held(git, host)


def test_a_qa_holds_the_checks_its_batch_changed_until_it_is_over(tmp_path, monkeypatch):
    """63dde3f6: QA of #1389 ran on one PC while the fix pass of another sent a fixer at
    the check #1389 had changed, and each rewrote it."""
    harness = start(tmp_path, tip=4, runs=[gate(SHA[4])])
    peer = holding(harness, monkeypatch)
    state, _ = harness.tend()
    assert state.status == qa_state.QA and state.checks == ["levels"]
    assert holders(peer) == {LEVELS: "robo-qa@pc-a"}
    assert holders(peer, "pc-a") == {LEVELS: "robo-qa@pc-a"}, "nor may its own PC's pass"
    assert not job_claims.claim(peer, LEVELS, job_claims.HARNESS, "pc-a").won
    harness.verdict("fail", "it reads one project of two")
    state, _ = harness.tend()
    assert state.status == qa_state.FIXING and LEVELS in holders(peer), "its fix is on the way"
    harness.now = NOW + robo_qa.FIX_DEADLINE
    state, _ = harness.tend()
    assert state.checks == [] and holders(peer) == {}, "waited for no longer: a fixer's now"


def test_a_pass_and_a_refused_launch_give_the_checks_back(tmp_path, monkeypatch):
    harness = start(tmp_path, tip=4, runs=[gate(SHA[4])])
    peer = holding(harness, monkeypatch)
    harness.code = 1
    state, line = harness.tend()
    assert "not started" in line and state.checks == [] and holders(peer) == {}
    harness.code = 0
    harness.tend()
    assert LEVELS in holders(peer)
    harness.verdict("pass", "read both")
    state, _ = harness.tend()
    assert state.status == qa_state.IDLE and state.checks == [] and holders(peer) == {}


def test_a_qa_is_told_of_the_fixer_already_at_a_check(tmp_path, monkeypatch):
    harness = start(tmp_path, tip=4, runs=[gate(SHA[4])])
    peer = holding(harness, monkeypatch)
    assert job_claims.claim(peer, LEVELS, job_claims.HARNESS, "pc-b").won
    state, _ = harness.tend()
    assert state.status == qa_state.QA and state.checks == []
    assert "checks/levels.toml (pc-b)" in harness.launched[-1]
    harness.verdict("pass", "fine")
    harness.tend()
    assert holders(peer, "pc-a") == {LEVELS: "pc-b"}, "the fixer's claim is not QA's to drop"
    assert robo_qa.leave_to_fixers({}) == ""


def test_a_claim_that_cannot_be_made_stops_no_qa(tmp_path):
    harness = start(tmp_path, tip=4, runs=[gate(SHA[4])])
    harness.repo.changed = "checks/levels.toml\n"
    harness.devkit = lambda *_a, **_k: done(128)
    state, _ = harness.tend()
    assert state.status == qa_state.QA and state.checks == ["levels"], "asked again next fire"


def test_changed_checks_reads_only_check_files():
    said = "checks/levels.toml\nchecks/levels.py\nchecks/Not An Id.toml\n"
    assert robo_qa.changed_checks(lambda *_a: done(0, said), "a", "b") == ("levels",)
    assert robo_qa.changed_checks(lambda *_a: done(128, said), "a", "b") == ()


def test_hold_checks_restamps_a_claim_already_held_and_not_one_just_taken(tmp_path, monkeypatch):
    harness = start(tmp_path)
    asked = []
    monkeypatch.setattr(robo_qa, "take_checks", lambda _p, ids, _s: (asked.append(ids) or ids, {}))
    before = qa_state.State(status=qa_state.QA, dispatched="x", checks=["levels"])
    assert robo_qa.hold_checks("tv", before, before, harness.seams()) == before
    assert asked == [["levels"]]
    sent = replace(before, dispatched="y")
    assert robo_qa.hold_checks("tv", before, sent, harness.seams()) == sent
    assert len(asked) == 1


def test_take_checks_claims_under_the_qa_holder(tmp_path, monkeypatch):
    harness = start(tmp_path)
    peer = holding(harness, monkeypatch)
    assert robo_qa.take_checks("tv", ["levels"], harness.seams()) == (["levels"], {})
    assert holders(peer) == {LEVELS: robo_qa.qa_holder()}
