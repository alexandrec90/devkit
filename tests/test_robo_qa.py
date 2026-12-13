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
import e2e_results  # noqa: E402 - after the sys.path insert, as every script test
import qa_state  # noqa: E402
import robo_qa  # noqa: E402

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
    5: {"number": 5, "title": "Fix the leveller", "body": "Within 2 LU."},
}


def done(code: int = 0, out: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], code, out, "")


class Repo:
    """A fake checkout whose origin/main is `tip`, and its GitHub."""

    def __init__(self, tip: int = 5, runs: list[dict] | None = None, prs: dict | None = None):
        self.tip = tip
        self.runs = runs if runs is not None else []
        self.prs = PRS if prs is None else prs

    def git(self, *args: str, **_kw) -> subprocess.CompletedProcess[str]:
        if args[0] == "fetch":
            return done()
        if args[0] == "symbolic-ref":
            return done(0, "refs/remotes/origin/main")
        if args[0] == "rev-parse":
            return done(0, SHA[self.tip])
        if args[0] == "merge-base":
            older, newer = SHA.index(args[2]), SHA.index(args[3])
            return done(0 if older <= newer else 1)
        if args[0] == "log":
            since, target = args[-1].split("..")
            lines = HISTORY[SHA.index(since) + 1 : SHA.index(target) + 1]
            return done(0, "\n".join(f"{sha}\t{subject}" for sha, subject in reversed(lines)))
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

    def seams(self) -> robo_qa.Seams:
        def launch(_project, _checkout, _base, prompt):
            self.launched.append(prompt)
            return (
                (self.code, "C:/trees/qa-tv", "") if self.code == 0 else (self.code, "", "refused")
            )

        return robo_qa.Seams(
            root=self.root,
            git_for=lambda _p: self.repo.git,
            gh_for=lambda _p: self.repo.gh,
            launch=launch,
            notify=lambda title, message: self.notified.append((title, message)),
            now=lambda: self.now,
        )

    def tend(self) -> tuple[qa_state.State, str]:
        state, line = robo_qa.tend("tv", self.root / "tv", self.seams())
        qa_state.save("tv", state, self.root)
        return state, line

    def verdict(self, result: str, why: str, at: _dt.datetime | None = None) -> None:
        state = qa_state.load("tv", self.root)
        at = at or self.now
        record = {"result": result, "why": why, "target": state.target, "at": at.isoformat()}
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


def test_a_machine_dispatches_only_when_its_fix_pass_does(tmp_path, monkeypatch):
    monkeypatch.setattr(robo_qa.project_registry, "setting", lambda *a, **k: "dispatch")
    assert robo_qa.dispatches_here(tmp_path)
    monkeypatch.setattr(robo_qa.project_registry, "setting", lambda *a, **k: "plan")
    assert not robo_qa.dispatches_here(tmp_path)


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
