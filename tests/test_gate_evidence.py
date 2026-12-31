"""`scripts/gate_evidence.py`: what the gate said, fetched through a `gh` that is a table.

Every `gh` here is a callable answering from a dict keyed by the argv prefix, so the
suite asserts what was asked and what was made of the answer, and never opens a network.
"""

from __future__ import annotations

import datetime as dt
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import fix_plan
import gate_evidence as ev

SUMMARY = "FAILED tests/test_x.py::test_y - assert 1 == 2\n"


class Table:
    """A `gh(*args)` answering `answers[prefix]` (JSON-dumped unless str) for the longest
    matching prefix, and exit 1 for anything unlisted. Records every argv in `calls`."""

    def __init__(self, answers: dict[tuple[str, ...], object], code: int = 0):
        self.answers = answers
        self.code = code
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, *args: str) -> subprocess.CompletedProcess[str]:
        self.calls.append(args)
        for length in range(len(args), 0, -1):
            if args[:length] in self.answers:
                out = self.answers[args[:length]]
                text = out if isinstance(out, str) else json.dumps(out)
                return subprocess.CompletedProcess(["gh", *args], self.code, text, "")
        return subprocess.CompletedProcess(["gh", *args], 1, "", "no")


def table(answers: dict[tuple[str, ...], object], code: int = 0) -> Table:
    return Table(answers, code)


@pytest.fixture(autouse=True)
def no_real_git(monkeypatch):
    """No test here may reach the real git: the reader fetches and asks for tips now.
    A test that wants answers installs its own `git_for` over this one."""
    monkeypatch.setattr(
        ev.sweep, "git_for", lambda _p: lambda *a: subprocess.CompletedProcess(a, 1, "", "")
    )


# --- the gate run behind a PR ----------------------------------------------------------


def test_the_run_at_the_head_sha_is_the_one_read():
    runs = [
        {"databaseId": 2, "headSha": "new", "conclusion": "failure"},
        {"databaseId": 1, "headSha": "old", "conclusion": "failure"},
    ]
    gh = table({("run", "list"): runs})
    assert ev.gate_run(gh, "agent/x", "old")["databaseId"] == 1
    assert gh.calls[0][:6] == ("run", "list", "--branch", "agent/x", "--workflow", "pr-gate.yml")


def test_a_run_for_another_sha_is_not_this_prs_evidence():
    """The list is the branch's recent runs; the one at a superseded push says nothing
    about the commit the PR is red on now."""
    gh = table({("run", "list"): [{"databaseId": 2, "headSha": "new"}]})
    assert ev.gate_run(gh, "agent/x", "old") == {}


def test_a_run_held_for_approval_yields_to_one_at_the_same_sha_that_ran():
    """carameli #527: a newer `pull_request` gate held as action_required, and an older
    dispatched gate that failed, both at the head. Only the second has jobs to read."""
    runs = [
        {"databaseId": 3, "headSha": "head", "conclusion": "action_required"},
        {"databaseId": 2, "headSha": "head", "conclusion": "failure"},
        {"databaseId": 1, "headSha": "old", "conclusion": "failure"},
    ]
    assert ev.gate_run(table({("run", "list"): runs}), "b", "head")["databaseId"] == 2


def test_a_run_held_for_approval_is_still_read_when_it_is_all_there_is():
    runs = [{"databaseId": 3, "headSha": "head", "conclusion": "action_required"}]
    assert ev.gate_run(table({("run", "list"): runs}), "b", "head")["databaseId"] == 3


def test_with_no_sha_the_newest_run_is_taken():
    gh = table({("run", "list"): [{"databaseId": 2, "headSha": "new"}, {"databaseId": 1}]})
    assert ev.gate_run(gh, "agent/x", "")["databaseId"] == 2


def test_a_gh_that_cannot_list_runs_is_no_run():
    assert ev.gate_run(table({}), "agent/x", "sha") == {}
    assert ev.gate_run(table({("run", "list"): "not json"}), "agent/x", "sha") == {}


def test_gh_json_is_the_parsed_stdout_and_none_for_any_failure_shape():
    """`fix-pass.py` lists adoption PRs through it too, so its failure shapes are shared."""
    ok = subprocess.CompletedProcess([], 0, stdout='[{"number": 1}]')
    assert ev.gh_json(ok) == [{"number": 1}]
    assert ev.gh_json(subprocess.CompletedProcess([], 1, stdout="[]")) is None
    assert ev.gh_json(subprocess.CompletedProcess([], 0, stdout="not json")) is None
    assert ev.gh_json(subprocess.CompletedProcess([], 0, stdout="")) is None
    assert ev.gh_json(object()) is None


def test_the_jobs_come_with_their_steps():
    jobs = [
        {
            "name": "Tests",
            "conclusion": "failure",
            "steps": [{"name": "s", "conclusion": "failure"}],
        }
    ]
    gh = table({("run", "view", "7"): {"jobs": jobs}})
    assert ev.run_jobs(gh, "7") == jobs
    assert ev.run_jobs(table({}), "7") == []


def test_jobs_gh_could_not_read_are_none_and_a_run_with_none_is_empty():
    assert ev.read_jobs(table({}), "7") is None
    assert ev.read_jobs(table({("run", "view", "7"): {"jobs": []}}), "7") == []


def test_reread_signs_by_every_runs_jobs_and_is_unread_when_one_says_nothing():
    jobs = [
        {
            "name": "Lint",
            "conclusion": "failure",
            "steps": [{"name": "Lint", "conclusion": "failure"}],
        }
    ]
    gh = table({("run", "view", "7"): {"jobs": jobs}})
    assert ev.reread(gh, ["7"], False, []) == (("Lint / Lint",), False)
    assert ev.reread(gh, ["7", "8"], False, []) == (("Lint / Lint",), True), "8 unread"
    conflicted = (fix_plan.CONFLICT,)
    assert ev.reread(table({}), ["7"], True, []) == (conflicted, False), "a conflict needs no run"


def test_the_download_lands_under_dest_and_the_logs_are_read_back(tmp_path):
    dest = tmp_path / "evidence"
    (dest / "stale.log").parent.mkdir()
    (dest / "stale.log").write_text("FAILED old::one", encoding="utf-8")

    def gh(*args):
        if args[:2] == ("run", "view"):
            return subprocess.CompletedProcess(["gh", *args], 0, "Tests\t\tnothing new\n", "")
        assert args[:3] == ("run", "download", "7")
        target = Path(args[args.index("-D") + 1]) / "test-failures"
        target.mkdir(parents=True)
        (target / "test-failures.log").write_text(SUMMARY, encoding="utf-8")
        return subprocess.CompletedProcess(["gh", *args], 0, "", "")

    assert ev.run_evidence(gh, "7", dest) == ([SUMMARY], []), "named, so no jobs asked for"
    assert not (dest / "stale.log").exists(), "an earlier run's logs must not survive"
    assert not (dest / ev.FAILED_LOG).exists(), "a log naming nothing new is not kept"


def test_a_failed_job_the_artifacts_do_not_cover_is_still_read_from_its_log(tmp_path):
    """sports_betting #48: the lint artifact named two files, so the failed Tests job's
    log was never read, and the fixer's prompt listed only the lint findings. It found
    the two ratchet failures by chance, and filed that the gate did not run them."""
    lint = "# lint\nsports_betting/historical.py:3: error: Library stubs not installed\n"
    tests_log = (
        "Tests\tHarness hook tests\t2026-09-29T21:40:00.0Z FAILED "
        "scripts/hooks/tests/test_structure_check.py::test_nothing_is_new_or_worse - x\n"
    )

    def gh(*args):
        if args[:2] == ("run", "download"):
            target = Path(args[args.index("-D") + 1]) / "lint-errors"
            target.mkdir(parents=True)
            (target / "lint-errors.log").write_text(lint, encoding="utf-8")
            return subprocess.CompletedProcess(["gh", *args], 0, "", "")
        assert args == ("run", "view", "7", "--log-failed")
        return subprocess.CompletedProcess(["gh", *args], 0, tests_log, "")

    dest = tmp_path / "e"
    texts, asked = ev.run_evidence(gh, "7", dest)
    named = fix_plan.signature_from_logs(texts)
    assert "scripts/hooks/tests/test_structure_check.py::test_nothing_is_new_or_worse" in named
    assert len(named) > 1, "the lint finding is still named beside it"
    assert asked == []
    assert (dest / ev.FAILED_LOG).read_text(encoding="utf-8") == tests_log


def test_a_junit_report_in_the_download_is_also_written_out_readable(tmp_path):
    """So a fixer reads `failures.txt`, not a one-line XML file it greps into a wall."""
    junit = (
        '<testsuite><testcase classname="tests.test_a" name="test_b">'
        '<failure message="assert 1 == 2">trace</failure></testcase></testsuite>'
    )

    def gh(*args):
        if "-D" in args:
            (Path(args[args.index("-D") + 1]) / "junit.xml").write_text(junit, encoding="utf-8")
        return subprocess.CompletedProcess(["gh", *args], 0, "", "")

    dest = tmp_path / "e"
    ev.run_evidence(gh, "7", dest)
    assert "FAILED tests/test_a.py::test_b" in (dest / ev.junit_report.READABLE).read_text(
        encoding="utf-8"
    )


def test_a_download_that_fails_reads_nothing_and_asks_for_the_jobs(tmp_path):
    jobs = [{"name": "Tests", "conclusion": "failure", "steps": []}]
    gh = table({("run", "view", "7"): {"jobs": jobs}, ("run", "view", "7", "--log-failed"): ""})
    assert ev.run_evidence(gh, "7", tmp_path / "e") == ([], jobs)


# The ledger report: carameli's frontend unit tests upload no artifact, so the fixer got
# `Frontend / Unit tests` and no test id, and dug through `--log-failed` itself.
FAILED_JOB_LOG = (
    "Frontend\tUnit tests\t2026-09-19T10:00:00.1234567Z \x1b[31m FAIL \x1b[39m "
    "src/Panel.test.tsx > Panel > hides on delete\n"
    "Frontend\tUnit tests\t2026-09-19T10:00:01.0000000Z Tests  1 failed | 40 passed\n"
)


def test_an_artifact_less_run_is_read_from_its_failed_log_and_the_log_is_kept(tmp_path):
    jobs = [{"name": "Frontend", "conclusion": "failure", "steps": []}]
    gh = table(
        {("run", "view", "7"): {"jobs": jobs}, ("run", "view", "7", "--log-failed"): FAILED_JOB_LOG}
    )
    texts, asked = ev.run_evidence(gh, "7", tmp_path / "e")
    assert fix_plan.signature_from_logs(texts) == ("src/Panel.test.tsx > Panel > hides on delete",)
    assert asked == [], "named by the log, so no coarse job names"
    saved = tmp_path / "e" / ev.FAILED_LOG
    assert saved.read_text(encoding="utf-8") == FAILED_JOB_LOG


def test_an_empty_artifact_is_not_left_beside_the_log_that_names_the_failure(tmp_path):
    """1b01678b: roguelike #52's gate predates the template's JUnit upload, so a red
    `Harness hook tests` step uploaded only the application suite's `test-failures.log`,
    empty because that suite passed. The failure was named in `failed-jobs.log`, but the
    fixer opened the empty artifact first and reported evidence that named nothing."""
    hook_log = (
        "Tests\tHarness hook tests\t2026-09-30T02:16:14Z FAILED scripts/hooks/tests/t.py::x\n"
    )
    answers = {("run", "view", "7", "--log-failed"): hook_log}

    def gh(*args):
        if args[:2] == ("run", "download"):
            target = Path(args[args.index("-D") + 1]) / "test-failures"
            target.mkdir(parents=True)
            (target / "test-failures.log").write_text("", encoding="utf-8")
            (target / "notes.log").write_text("kept", encoding="utf-8")
            (Path(args[args.index("-D") + 1]) / "lint-errors").mkdir()
            (Path(args[args.index("-D") + 1]) / "lint-errors" / "lint-errors.log").touch()
            return subprocess.CompletedProcess(["gh", *args], 0, "", "")
        return table(answers)(*args)

    dest = tmp_path / "e"
    texts, asked = ev.run_evidence(gh, "7", dest)
    assert fix_plan.signature_from_logs(texts) == ("scripts/hooks/tests/t.py::x",)
    assert asked == []
    assert not (dest / "test-failures" / "test-failures.log").exists()
    assert (dest / "test-failures" / "notes.log").read_text(encoding="utf-8") == "kept"
    assert not (dest / "lint-errors").exists(), "a directory left empty goes too"
    assert (dest / ev.FAILED_LOG).is_file()


def test_drop_empty_leaves_dest_itself_and_every_file_with_content(tmp_path):
    (tmp_path / "a" / "b").mkdir(parents=True)
    (tmp_path / "a" / "b" / "empty.log").touch()
    (tmp_path / "a" / "full.log").write_text("x", encoding="utf-8")
    (tmp_path / "c").mkdir()
    assert ev.drop_empty(tmp_path) == ["a/b/empty.log"]
    assert sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*")) == [
        "a",
        "a/full.log",
    ]
    assert ev.drop_empty(tmp_path / "missing") == []
    assert ev.drop_empty(tmp_path / "a" / "full.log") == [], "a file is not a directory"


def still_running(answers: dict[tuple[str, ...], object]) -> Table:
    """A table whose `--log-failed` refuses, as `gh` does while any job is still going."""

    class Running(Table):
        def __call__(self, *args: str) -> subprocess.CompletedProcess[str]:
            if "--log-failed" in args:
                self.calls.append(args)
                refusal = "run 7 is still in progress; logs will be available when it is complete"
                return subprocess.CompletedProcess(["gh", *args], 1, "", refusal)
            return super().__call__(*args)

    return Running(answers)


def test_a_run_still_in_progress_is_read_from_each_failed_jobs_own_log(tmp_path):
    """11b11cc6: `--log-failed` refused PR #447's run while another job was still going,
    and the fixer's prompt said no artifact came down. The failed job's own log did."""
    jobs = [
        {"databaseId": 108897638606, "name": "Tests", "conclusion": "failure", "steps": []},
        {"databaseId": 108897638607, "name": "Lint", "conclusion": "", "steps": []},
    ]
    endpoint = "repos/{owner}/{repo}/actions/jobs/108897638606/logs"
    job_log = "2026-09-28T10:00:00.1234567Z \x1b[31mFAILED tests/test_x.py::test_y - boom\n"
    gh = still_running(
        {
            ("run", "view", "7"): {"jobs": jobs},
            ("api", "--allow-escape-sequences", endpoint): job_log,
        }
    )
    texts, asked = ev.run_evidence(gh, "7", tmp_path / "e")
    assert fix_plan.signature_from_logs(texts) == ("tests/test_x.py::test_y",)
    assert asked == []
    saved = (tmp_path / "e" / ev.FAILED_LOG).read_text(encoding="utf-8")
    assert saved == f"Tests\t\t{job_log}"
    assert not any("108897638607" in " ".join(call) for call in gh.calls), "not failed"


def test_a_run_read_by_hand_while_still_going_prints_the_failed_jobs_log(monkeypatch, capsys):
    """a826d159: a session met `--log-failed`'s "still in progress" and then `gh api`'s
    escape-sequence refusal reading a run by hand; `log` reads it as the pass does."""
    jobs = [{"databaseId": 5, "name": "Lint", "conclusion": "failure", "steps": []}]
    endpoint = "repos/{owner}/{repo}/actions/jobs/5/logs"
    gh = still_running(
        {
            ("run", "view", "7"): {"jobs": jobs},
            ("api", "--allow-escape-sequences", endpoint): "\x1b[31mE501\n",
        }
    )
    assert ev.run_log(gh, "7") == "Lint\t\tE501\n", "colour codes stripped"
    done = table({("run", "view", "7", "--log-failed"): "Lint\tstep\tE501\n"})
    assert ev.run_log(done, "7") == "Lint\tstep\tE501\n"
    assert len(done.calls) == 1, "a finished run is one fetch"

    bound: list[Path] = []
    monkeypatch.setattr(ev.sweep, "gh_for", lambda path: bound.append(path) or gh)
    assert ev.main(["log", "7", "--repo-dir", "x"]) == 0
    assert capsys.readouterr().out == "Lint\t\tE501\n" and bound == [Path("x")]
    monkeypatch.setattr(ev.sweep, "gh_for", lambda _path: table({}))
    assert ev.main(["log", "7"]) == 1
    assert "no failed job with a log yet" in capsys.readouterr().err


def test_only_a_failed_job_with_an_id_has_its_log_read():
    jobs = [
        {"databaseId": 1, "name": "A\tB", "conclusion": "failure"},
        {"databaseId": 2, "name": "C", "conclusion": "success"},
        {"name": "D", "conclusion": "failure"},
    ]
    gh = table({("api", "--allow-escape-sequences"): "one\ntwo\n"})
    assert ev.failed_job_logs(gh, jobs) == "A B\t\tone\nA B\t\ttwo\n", "a tab stays a column"
    assert [call[-1] for call in gh.calls] == ["repos/{owner}/{repo}/actions/jobs/1/logs"]
    assert ev.failed_job_logs(table({}), jobs) == "", "a refused fetch is no log"


def test_a_job_log_that_names_nothing_hands_back_the_jobs_already_read(tmp_path):
    jobs = [{"databaseId": 9, "name": "Tests", "conclusion": "timed_out", "steps": []}]
    gh = still_running(
        {
            ("run", "view", "7"): {"jobs": jobs},
            ("api", "--allow-escape-sequences", "repos/{owner}/{repo}/actions/jobs/9/logs"): "x\n",
        }
    )
    assert ev.run_evidence(gh, "7", tmp_path / "e") == (["Tests\t\tx\n"], jobs)
    assert sum(call[:2] == ("run", "view") and "--json" in call for call in gh.calls) == 1


def test_a_log_that_names_nothing_still_falls_back_to_the_jobs(tmp_path):
    jobs = [{"name": "Frontend", "conclusion": "failure", "steps": [{"name": "s"}]}]
    gh = table(
        {("run", "view", "7"): {"jobs": jobs}, ("run", "view", "7", "--log-failed"): "x\ty\tz\n"}
    )
    texts, asked = ev.run_evidence(gh, "7", tmp_path / "e")
    assert asked == jobs and fix_plan.signature(False, texts, asked) == ("Frontend",)


JUNIT = (
    '<?xml version="1.0" encoding="utf-8"?><testsuites><testsuite name="pytest">'
    '<testcase classname="scripts.hooks.tests.test_contract" name="test_drop">'
    '<failure message="KeyError">boom</failure></testcase>'
    '<testcase classname="tests.test_unit.TestShape" name="test_p[a-b]">'
    '<error message="x">x</error></testcase>'
    "</testsuite></testsuites>"
)


def artifact_gh(files: dict[str, str], jobs: list[dict] | None = None):
    """A `gh` whose run downloads `files` (relative path -> text) and views `jobs`."""

    def gh(*args):
        if args[:2] == ("run", "list"):
            return subprocess.CompletedProcess(
                args, 0, json.dumps([{"databaseId": 7, "headSha": "sha1"}]), ""
            )
        if args[:2] == ("run", "download"):
            for rel, text in files.items():
                target = Path(args[-1]) / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8")
            return subprocess.CompletedProcess(args, 0, "", "")
        if args[:2] == ("run", "view"):
            return subprocess.CompletedProcess(args, 0, json.dumps({"jobs": jobs or []}), "")
        if "--log-failed" in args:  # asked beside every artifact; this run's names nothing
            return subprocess.CompletedProcess(args, 0, "", "")
        raise AssertionError(f"unexpected {args}")

    return gh


def test_an_empty_log_beside_a_junit_report_is_signed_by_the_report(monkeypatch, tmp_path):
    """carameli #389: an empty `lint-errors.log` and three failures in `junit-hooks.xml`
    read as "no artifact and no failed step named", so the fixer went out blind."""
    gh = artifact_gh({"lint-errors/lint-errors.log": "", "test-results/junit-hooks.xml": JUNIT})
    monkeypatch.setattr(ev.sweep, "gh_for", lambda _p: gh)
    failure = ev.read_pr(tmp_path, ev.pr_failure("carameli", pr()), tmp_path / "ev")
    assert failure.signature == (
        "scripts/hooks/tests/test_contract.py::test_drop",
        "tests/test_unit.py::TestShape::test_p[a-b]",
    )


def test_an_artifact_that_names_nothing_still_asks_for_the_failed_steps(monkeypatch, tmp_path):
    jobs = [
        {
            "name": "Backend",
            "conclusion": "failure",
            "steps": [{"name": "Tests", "conclusion": "failure"}],
        }
    ]
    gh = artifact_gh({"lint-errors/lint-errors.log": ""}, jobs)
    monkeypatch.setattr(ev.sweep, "gh_for", lambda _p: gh)
    failure = ev.read_pr(tmp_path, ev.pr_failure("carameli", pr()), tmp_path / "ev")
    assert failure.signature == ("Backend / Tests",)


# --- scheduled failures ----------------------------------------------------------------


def test_only_the_reporters_issues_are_nightlies():
    issues = [
        {"number": 7, "title": "Nightly workflow is failing", "body": "", "url": "u"},
        {"number": 8, "title": "Nightly is slow", "body": "", "url": "u"},
    ]
    gh = table({("issue", "list"): issues})
    assert [i["number"] for i in ev.nightly_issues(gh)] == [7]
    assert ev.workflow_from_title("Nightly workflow is failing") == "Nightly"
    assert ev.workflow_from_title("Nightly is slow") == ""


def test_the_run_is_read_off_the_issues_facts_table():
    body = "| Run | https://github.com/x/y/actions/runs/35262286741 |"
    assert ev.run_id_from_body(body) == "35262286741"
    assert ev.run_id_from_body("no run here") == ""


# --- the newest release --------------------------------------------------------------


def test_the_newest_tag_is_slugified_like_a_branch(monkeypatch, tmp_path):
    def git(*args):
        assert args == ("tag", "--sort=-v:refname")
        return subprocess.CompletedProcess(["git", *args], 0, "v0.11.21\nv0.11.20\n", "")

    monkeypatch.setattr(ev.sweep, "git_for", lambda _p: git)
    assert ev.newest_release(tmp_path) == "v0.11.21"
    assert ev.tb.slugify(ev.newest_release(tmp_path)) == "v0-11-21", (
        "the plan compares it to adoption branch names, which are slugs"
    )


def test_the_newest_release_is_read_as_written(monkeypatch, tmp_path):
    monkeypatch.setattr(
        ev.sweep,
        "git_for",
        lambda _p: lambda *a: subprocess.CompletedProcess(a, 0, "v0.11.21\nv0.11.20\n", ""),
    )
    assert ev.newest_release(tmp_path) == "v0.11.21"


def test_no_tags_is_no_answer(monkeypatch, tmp_path):
    monkeypatch.setattr(
        ev.sweep, "git_for", lambda _p: lambda *a: subprocess.CompletedProcess(a, 1, "", "")
    )
    assert ev.newest_release(tmp_path) == ""


# --- collecting everything red ------------------------------------------------------------


def pr(**fields) -> dict:
    base = {
        "number": 412,
        "title": "T",
        "url": "u/412",
        "headRefName": "agent/x",
        "baseRefName": "main",
        "headRefOid": "sha1",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "statusCheckRollup": [{"conclusion": "FAILURE"}],
    }
    base.update(fields)
    return base


def test_the_evidence_root_sits_in_the_projects_root(tmp_path):
    """Outside every checkout, so no project's tree gains an untracked directory, and
    beside the checkouts so one machine has one place to clear."""
    assert ev.evidence_root(tmp_path) == tmp_path / ".evidence"


@pytest.mark.parametrize(
    ("moved", "settling"),
    [
        ("2026-12-30T11:45:00Z", True),
        ("2026-12-30T11:29:00Z", False),
        ("2026-12-30T11:45:00", False),  # no zone: cannot be compared, so not held
        ("", False),
        (None, False),
    ],
)
def test_a_pr_that_moved_minutes_ago_is_settling(moved, settling):
    now = dt.datetime(2026, 12, 30, 12, 0, tzinfo=dt.UTC)
    assert ev.is_settling(pr(updatedAt=moved), now) is settling
    assert ev.pr_failure("carameli", pr(updatedAt=moved), now).settling is settling


def test_a_pr_becomes_a_failure_with_its_branch_sha_and_reason():
    failure = ev.pr_failure("carameli", pr())
    assert (failure.kind, failure.project, failure.number) == (fix_plan.PR, "carameli", 412)
    assert (failure.head, failure.base, failure.sha) == ("agent/x", "main", "sha1")
    assert failure.reason == "1 check failing"


def test_reading_a_pr_downloads_the_run_at_its_sha_and_signs_it(monkeypatch, tmp_path):
    runs = [{"databaseId": 7, "headSha": "sha1"}]

    def gh(*args):
        if args[:2] == ("run", "list"):
            return subprocess.CompletedProcess(args, 0, json.dumps(runs), "")
        if args[:2] == ("run", "download"):
            target = Path(args[-1]) / "test-failures"
            target.mkdir(parents=True)
            (target / "test-failures.log").write_text(SUMMARY, encoding="utf-8")
            return subprocess.CompletedProcess(args, 0, "", "")
        if "--log-failed" in args:  # asked beside every artifact; this run's names nothing
            return subprocess.CompletedProcess(args, 0, "", "")
        raise AssertionError(f"unexpected {args}")

    monkeypatch.setattr(ev.sweep, "gh_for", lambda _p: gh)
    failure = ev.read_pr(tmp_path, ev.pr_failure("carameli", pr()), tmp_path / "ev")
    assert failure.signature == ("tests/test_x.py::test_y",)
    assert failure.run_id == "7"
    assert Path(failure.evidence) == tmp_path / "ev" / "carameli-pr-412"


def test_without_an_artifact_the_steps_are_asked_for(monkeypatch, tmp_path):
    gh = table(
        {
            ("run", "list"): [{"databaseId": 7, "headSha": "sha1"}],
            ("run", "view"): {"jobs": [{"name": "Drift", "conclusion": "failure", "steps": []}]},
            ("run", "view", "7", "--log-failed"): "",
        }
    )
    monkeypatch.setattr(ev.sweep, "gh_for", lambda _p: gh)
    failure = ev.read_pr(tmp_path, ev.pr_failure("carameli", pr()), tmp_path / "ev")
    assert failure.signature == ("Drift (never started a step)",)
    assert failure.evidence == ""


# roguelike's gate run 37364441127 as `gh` gave it: three jobs cancelled with no step
# run, each annotated by GitHub, beside two that passed.
NOT_ACQUIRED = "The job was not acquired by Runner of type hosted even after multiple attempts"
LOST_JOBS = [
    {"databaseId": 11, "name": "Tests", "conclusion": "cancelled", "steps": []},
    {"databaseId": 12, "name": "Lint", "conclusion": "cancelled", "steps": []},
    {"databaseId": 13, "name": "Drift", "conclusion": "success", "steps": [{"name": "s"}]},
]


def lost_gh(jobs: list[dict], said: dict[int, list[str]]) -> Table:
    """A run that downloads nothing and views `jobs`, whose check runs say `said`."""
    answers: dict[tuple[str, ...], object] = {
        ("run", "list"): [{"databaseId": 7, "headSha": "sha1"}],
        ("run", "view"): {"jobs": jobs},
        ("run", "view", "7", "--log-failed"): "",
    }
    for job_id, messages in said.items():
        path = f"repos/{{owner}}/{{repo}}/check-runs/{job_id}/annotations"
        answers[("api", path)] = [{"message": m, "annotation_level": "failure"} for m in messages]
    return table(answers)


def test_red_jobs_no_runner_took_are_named_and_any_other_red_is_not():
    """c354f451: the only failures were jobs GitHub never gave a runner -- zero steps,
    nothing logged -- and a fixer was sent at them. Anything less certain is the code's."""
    said = {11: [NOT_ACQUIRED, "ubuntu-latest will migrate"], 12: [NOT_ACQUIRED]}
    assert ev.runner_lost(lost_gh(LOST_JOBS, said), LOST_JOBS) == ("Lint", "Tests")
    assert ev.runner_lost(lost_gh(LOST_JOBS, {11: [NOT_ACQUIRED]}), LOST_JOBS) == (), (
        "a cancelled job whose check run says nothing about its runner is not one"
    )
    ran = [{**LOST_JOBS[0], "steps": [{"name": "Set up job"}]}, LOST_JOBS[1]]
    assert ev.runner_lost(lost_gh(ran, said), ran) == (), "a job that ran a step had a runner"
    assert ev.runner_lost(lost_gh(LOST_JOBS, said), LOST_JOBS[2:]) == (), "nothing red"
    assert ev.job_annotations(table({}), 11) == [], "a gh that cannot say says nothing"


def test_a_pr_whose_red_jobs_never_got_a_runner_is_marked_for_a_re_run(monkeypatch, tmp_path):
    said = {11: [NOT_ACQUIRED], 12: [NOT_ACQUIRED]}
    monkeypatch.setattr(ev.sweep, "gh_for", lambda _p: lost_gh(LOST_JOBS, said))
    failure = ev.read_pr(tmp_path, ev.pr_failure("roguelike", pr()), tmp_path / "ev")
    assert failure.lost_runs == ("7",)
    assert failure.signature == (f"Lint / {fix_plan.NO_RUNNER}", f"Tests / {fix_plan.NO_RUNNER}")
    assert fix_plan.plan([failure], "", ())[0].action == fix_plan.RERUN
    assert failure.signature == ev.lost_signature(("Lint", "Tests"))
    monkeypatch.setattr(ev.sweep, "gh_for", lambda _p: lost_gh(LOST_JOBS, {11: [NOT_ACQUIRED]}))
    failure = ev.read_pr(tmp_path, ev.pr_failure("roguelike", pr()), tmp_path / "ev")
    assert failure.lost_runs == (), "one red job with a cause of its own keeps the fixer"


def test_runs_off_the_rollup_are_lost_only_when_every_one_of_them_is(tmp_path):
    """Two runs behind the failing checks: one that lost its runner and one that failed
    a step is a failure in the code, and its fixer still goes."""
    said = {11: [NOT_ACQUIRED], 12: [NOT_ACQUIRED]}
    gh = lost_gh(LOST_JOBS, said)
    gh.answers[("run", "view", "8", "--log-failed")] = ""
    texts, jobs, lost = ev.read_runs(gh, ["7", "8"], tmp_path / "ev")
    assert (texts, lost) == ([], ("Lint", "Tests")), "one entry per job name, as a signature"
    assert len(jobs) == 2 * len(LOST_JOBS)
    failed = [{"databaseId": 21, "name": "Tests", "conclusion": "failure", "steps": [{}]}]
    gh.answers[("run", "view", "8")] = {"jobs": failed}
    assert ev.read_runs(gh, ["7", "8"], tmp_path / "ev")[2] == ()


def test_a_default_branch_whose_red_jobs_never_got_a_runner_is_marked_too(monkeypatch, tmp_path):
    branch_world(monkeypatch, "failure", "", "")
    gh = lost_gh(LOST_JOBS, {11: [NOT_ACQUIRED], 12: [NOT_ACQUIRED]})
    gh.answers[("run", "list")] = [
        {"databaseId": 7, "status": "completed", "conclusion": "failure", "headSha": "fb17a310"}
    ]
    monkeypatch.setattr(ev.sweep, "gh_for", lambda _p: gh)
    green, failure = ev.read_default_branch("roguelike", tmp_path, tmp_path / "ev")
    assert green is False and failure is not None
    assert failure.lost_runs == ("7",)
    assert failure.signature == (f"Lint / {fix_plan.NO_RUNNER}", f"Tests / {fix_plan.NO_RUNNER}")


# productivity-tracker's PR Gate run 40962955157 as `gh` gave it: every job `failure`
# with zero steps, each annotated with GitHub's billing refusal beside a runner notice.
BILLING = (
    "The job was not started because recent account payments have failed or your spending "
    "limit needs to be increased. Please check the 'Billing & plans' section in your settings"
)
REFUSED_JOBS = [
    {"databaseId": 11, "name": "Tests", "conclusion": "failure", "steps": []},
    {"databaseId": 12, "name": "Lint", "conclusion": "failure", "steps": []},
]
REFUSED_SAID = {11: [BILLING, "The ubuntu-latest label will migrate"], 12: [BILLING]}


def test_red_jobs_billing_refused_are_named_and_any_other_red_is_not():
    assert ev.billing_refused(lost_gh(REFUSED_JOBS, REFUSED_SAID), REFUSED_JOBS) == (
        "Lint",
        "Tests",
    )
    one = {11: [BILLING], 12: [NOT_ACQUIRED]}
    assert ev.billing_refused(lost_gh(REFUSED_JOBS, one), REFUSED_JOBS) == ()
    assert ev.unstarted_for(lost_gh(REFUSED_JOBS, one), REFUSED_JOBS[1:], ev.RUNNER_LOST) == (
        "Lint",
    )
    assert ev.runner_lost(lost_gh(REFUSED_JOBS, REFUSED_SAID), REFUSED_JOBS) == ()


def test_the_billing_signature_is_asked_only_of_jobs_that_never_started():
    gh = lost_gh(REFUSED_JOBS, REFUSED_SAID)
    unstarted = ("Lint (never started a step)", "Tests (never started a step)")
    assert ev.billing_signature(gh, unstarted, REFUSED_JOBS) == (
        f"Lint / {fix_plan.NO_BILLING}",
        f"Tests / {fix_plan.NO_BILLING}",
    )
    asked = len(gh.calls)
    assert ev.billing_signature(gh, ("Tests / Pytest",), REFUSED_JOBS) == ("Tests / Pytest",)
    assert len(gh.calls) == asked, "a run that named a failure costs no annotation read"
    quiet = lost_gh(REFUSED_JOBS, {})
    assert ev.billing_signature(quiet, unstarted, REFUSED_JOBS) == unstarted


def test_a_pr_gate_refused_over_billing_is_skipped_as_a_persons_step(monkeypatch, tmp_path):
    """productivity-tracker #3, social-scraper #108: the shared signature of four jobs
    that never started folded both into a devkit session, which could change nothing."""
    gh = lost_gh(REFUSED_JOBS, REFUSED_SAID)
    gh.answers[("run", "view", "7", "--json", "attempt")] = {"attempt": 2}
    monkeypatch.setattr(ev.sweep, "gh_for", lambda _p: gh)
    failure = ev.read_pr(tmp_path, ev.pr_failure("productivity-tracker", pr()), tmp_path / "ev")
    assert failure.signature == (f"Lint / {fix_plan.NO_BILLING}", f"Tests / {fix_plan.NO_BILLING}")
    assert (failure.lost_runs, failure.attempt) == ((), 0)
    [decision] = fix_plan.plan([failure], "", ())
    assert decision.action == fix_plan.SKIP
    assert f"{fix_plan.harness_triage.PERSON_STEP} {fix_plan.BILLING_STEP}" in decision.note


def test_a_default_branch_refused_over_billing_is_signed_so(monkeypatch, tmp_path):
    branch_world(monkeypatch, "failure", "", "")
    gh = lost_gh(REFUSED_JOBS, REFUSED_SAID)
    gh.answers[("run", "list")] = [
        {"databaseId": 7, "status": "completed", "conclusion": "failure", "headSha": "fb17a310"}
    ]
    monkeypatch.setattr(ev.sweep, "gh_for", lambda _p: gh)
    green, failure = ev.read_default_branch("social-scraper", tmp_path, tmp_path / "ev")
    assert green is False and failure is not None
    assert fix_plan.is_billing_refused(failure.signature)
    assert failure.lost_runs == ()


def test_a_run_whose_jobs_never_started_is_read_with_its_attempt(monkeypatch, tmp_path):
    """carameli PR Gate run 37363944090: one job cancelled with zero steps. The plan
    re-runs a first attempt like that instead of sending a session, so its attempt is
    read -- and only then, one call, never for a run with a failure to name."""
    jobs = [{"name": "Backend unit + integration", "conclusion": "cancelled", "steps": []}]
    gh = table(
        {
            ("run", "list"): [{"databaseId": 7, "headSha": "sha1"}],
            ("run", "view", "7", "--json", "jobs,conclusion,headSha,url"): {"jobs": jobs},
            ("run", "view", "7", "--json", "attempt"): {"attempt": 1},
            ("run", "view", "7", "--log-failed"): "",
        }
    )
    monkeypatch.setattr(ev.sweep, "gh_for", lambda _p: gh)
    failure = ev.read_pr(tmp_path, ev.pr_failure("carameli", pr()), tmp_path / "ev")
    assert failure.signature == ("Backend unit + integration (never started a step)",)
    assert failure.attempt == 1
    [decision] = fix_plan.plan([failure], "", ())
    assert decision.action == fix_plan.RERUN


def test_the_attempt_is_asked_for_only_of_a_runner_side_signature():
    gh = table({("run", "view", "7", "--json", "attempt"): {"attempt": 2}})
    assert ev.run_attempt(gh, "7", ("Drift (never started a step)",)) == 2
    assert ev.run_attempt(gh, "7", ("Tests / Initialize containers",)) == 2
    assert ev.run_attempt(gh, "7", ("Tests / Suite",)) == 0
    assert ev.run_attempt(gh, "", ("Drift (never started a step)",)) == 0
    assert len(gh.calls) == 2
    for said in ({"attempt": "x"}, [], "not json"):
        assert (
            ev.run_attempt(table({("run", "view"): said}), "7", ("J (never started a step)",)) == 0
        )


def test_a_conflict_with_no_run_is_still_signed(monkeypatch, tmp_path):
    monkeypatch.setattr(ev.sweep, "gh_for", lambda _p: table({}))
    conflicted = pr(mergeable="CONFLICTING", statusCheckRollup=[])
    failure = ev.read_pr(tmp_path, ev.pr_failure("carameli", conflicted), tmp_path / "ev")
    assert failure.signature == (fix_plan.CONFLICT,)


def test_an_issue_becomes_a_nightly_failure_on_the_default_branch(monkeypatch, tmp_path):
    issue = {
        "number": 9,
        "title": "Nightly workflow is failing",
        "body": "| Run | https://github.com/x/y/actions/runs/55 |",
        "url": "u/9",
    }
    gh = table(
        {("run", "view"): {"jobs": [{"name": "Suite", "conclusion": "failure", "steps": []}]}}
    )
    monkeypatch.setattr(ev.sweep, "gh_for", lambda _p: gh)
    monkeypatch.setattr(
        ev.sweep, "git_for", lambda _p: lambda *a: subprocess.CompletedProcess(a, 1, "", "")
    )
    monkeypatch.setattr(ev.tb, "detect_default_branch", lambda _git, fallback="main": "master")
    failure = ev.read_issue("carameli", tmp_path, issue, tmp_path / "ev")
    assert (failure.kind, failure.number, failure.workflow) == (fix_plan.NIGHTLY, 9, "Nightly")
    unstarted = ("Suite (never started a step)",)
    assert (failure.base, failure.run_id, failure.signature) == ("master", "55", unstarted)


NIGHTLY_YML = """\
name: Nightly
on:
  schedule:
    - cron: '0 3 * * *'
  workflow_dispatch:
jobs:
  suite:
    name: Full suite
"""

ISSUE_69 = {
    "number": 69,
    "title": "Nightly workflow is failing",
    "body": "| Run | https://github.com/x/ibkr_trader/actions/runs/55 |",
    "url": "u/69",
}


def nightly_world(monkeypatch, tmp_path, runs: list[dict], yml: str = NIGHTLY_YML) -> list:
    """ibkr_trader on 09-28: issue #69 names run 55 at `old`, and main is at `new`."""
    (tmp_path / ".github" / "workflows").mkdir(parents=True)
    (tmp_path / ".github" / "workflows" / "nightly.yml").write_text(yml, encoding="utf-8")
    calls: list[tuple[str, ...]] = []

    def gh(*args):
        calls.append(args)
        if args[:2] == ("run", "list"):
            return subprocess.CompletedProcess(args, 0, json.dumps(runs), "")
        if args[:2] == ("run", "download"):
            (Path(args[-1]) / "test-failures.log").write_text(SUMMARY, encoding="utf-8")
            return subprocess.CompletedProcess(args, 0, "", "")
        if args[:2] == ("run", "view") and args[-1] == "headSha":
            return subprocess.CompletedProcess(args, 0, '{"headSha": "old"}', "")
        return subprocess.CompletedProcess(args, 1, "", "no")

    monkeypatch.setattr(ev.sweep, "gh_for", lambda _p: gh)
    monkeypatch.setattr(
        ev.sweep, "git_for", lambda _p: lambda *a: subprocess.CompletedProcess(a, 0, "new\n", "")
    )
    monkeypatch.setattr(ev.tb, "detect_default_branch", lambda _git, fallback="main": "main")
    return calls


def run_at(sha: str, run_id: int = 70, status: str = "completed", conclusion: str = "failure"):
    return {"databaseId": run_id, "status": status, "conclusion": conclusion, "headSha": sha}


def test_a_nightly_red_before_the_tip_is_read_with_the_tip_for_a_re_run(monkeypatch, tmp_path):
    """85219e18: the issue's run was at 59a4ef5, main at b31b60c already carried the fix."""
    calls = nightly_world(monkeypatch, tmp_path, [run_at("old")])
    failure = ev.read_issue("ibkr_trader", tmp_path, ISSUE_69, tmp_path / "ev")
    assert failure is not None
    assert (failure.run_id, failure.sha, failure.tip) == ("55", "old", "new")
    assert (failure.rerun_file, failure.tip_running) == ("nightly.yml", False)
    assert failure.signature == ("tests/test_x.py::test_y",)
    assert ("run", "list", "--branch", "main", "--workflow", "nightly.yml") == calls[0][:6]
    assert fix_plan.plan([failure], "", ())[0].action == fix_plan.RERUN


def test_a_nightly_red_at_the_tip_is_read_from_the_run_there(monkeypatch, tmp_path):
    nightly_world(monkeypatch, tmp_path, [run_at("new", 71), run_at("old")])
    failure = ev.read_issue("ibkr_trader", tmp_path, ISSUE_69, tmp_path / "ev")
    assert failure is not None
    assert (failure.run_id, failure.sha, failure.tip) == ("71", "new", "new")
    assert fix_plan.plan([failure], "", ())[0].action == fix_plan.DISPATCH


def test_a_nightly_green_at_the_tip_is_nothing_to_fix(monkeypatch, tmp_path):
    """The reporter closes the issue on that run; the pass sends nobody meanwhile."""
    nightly_world(monkeypatch, tmp_path, [run_at("new", 72, conclusion="success")])
    assert ev.read_issue("ibkr_trader", tmp_path, ISSUE_69, tmp_path / "ev") is None


def test_the_scheduled_workflow_is_read_at_the_tip_and_its_green_run_named(monkeypatch, tmp_path):
    """What `fix_issues` closes on: the run that judged the tip green, and nothing else."""
    green = {**run_at("new", 72, conclusion="success"), "url": "https://run/72"}
    nightly_world(monkeypatch, tmp_path, [green, run_at("old")])
    base, file, runs, tip = ev.scheduled_at_tip(tmp_path, "Nightly")
    assert (base, file, tip) == ("main", "nightly.yml", "new")
    assert ev.green_at_tip(runs, tip) == green
    assert ev.green_at_tip([run_at("new", 71)], "new") == {}, "red at the tip"
    assert ev.green_at_tip([run_at("old", 70, conclusion="success")], "new") == {}, "not the tip"
    assert ev.green_at_tip(runs, "") == {}


def test_a_nightly_with_a_run_going_at_the_tip_downloads_nothing(monkeypatch, tmp_path):
    calls = nightly_world(
        monkeypatch, tmp_path, [run_at("new", 73, "in_progress", ""), run_at("old")]
    )
    failure = ev.read_issue("ibkr_trader", tmp_path, ISSUE_69, tmp_path / "ev")
    assert failure is not None and failure.tip_running
    assert not [c for c in calls if c[:2] == ("run", "download")]


def test_a_workflow_that_takes_no_dispatch_has_no_file_to_re_run(monkeypatch, tmp_path):
    nightly_world(monkeypatch, tmp_path, [], NIGHTLY_YML.replace("  workflow_dispatch:\n", ""))
    assert ev.dispatchable_file(tmp_path, "Nightly") == ""
    assert ev.dispatchable_file(tmp_path / "absent", "Nightly") == ""


def test_the_dispatchable_file_is_the_one_titled_for_the_workflow(tmp_path):
    workflows = tmp_path / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "nightly.yml").write_text(NIGHTLY_YML, encoding="utf-8")
    (workflows / "weekly.yml").write_text(NIGHTLY_YML.replace("Nightly", "Weekly"), "utf-8")
    assert ev.dispatchable_file(tmp_path, "Weekly") == "weekly.yml"
    assert ev.dispatchable_file(tmp_path, "Nightly") == "nightly.yml"
    assert ev.dispatchable_file(tmp_path, "Monthly") == ""


def test_a_runs_head_is_its_commit_or_nothing():
    assert ev.run_head(table({("run", "view"): {"headSha": "abc"}}), "5") == "abc"
    assert ev.run_head(table({}), "5") == ""


def test_collect_drops_a_nightly_green_at_the_tip(monkeypatch, tmp_path):
    root = tmp_path / "w"
    root.mkdir()
    monkeypatch.setattr(ev, "read_issue", lambda *a: None)
    issues = [{"number": 9, "title": "Nightly workflow is failing", "body": "", "url": ""}]
    monkeypatch.setattr(ev.sweep, "gh_for", lambda _d: table({("issue", "list"): issues}))
    assert ev.collect(root, {"carameli": []}) == []


def test_a_registered_checkout_missing_from_disk_costs_its_issues_not_the_pass():
    """79505f2b: productivity-tracker was registered with no checkout in the projects
    root, `gh` refused its cwd with `NotADirectoryError: [WinError 267]`, and the
    whole collect step raised -- no project's red PRs reached the pass that night.
    `broken_prs` already answers empty on the same failure."""

    def refused(*_args: str):
        raise NotADirectoryError(267, "The directory name is invalid")

    assert ev.nightly_issues(refused) == []


def test_collect_reads_every_red_pr_and_every_tracker_issue(monkeypatch, tmp_path):
    root = tmp_path / "w"
    root.mkdir()
    seen: list[str] = []
    monkeypatch.setattr(
        ev, "read_pr", lambda _d, f, _r: seen.append(f"pr {f.project}#{f.number}") or f
    )
    monkeypatch.setattr(
        ev,
        "read_issue",
        lambda p, _d, i, _r: (
            seen.append(f"issue {p}#{i['number']}")
            or fix_plan.Failure(fix_plan.NIGHTLY, p, i["number"], "", "")
        ),
    )
    issues = {
        "carameli": [{"number": 9, "title": "Nightly workflow is failing", "body": "", "url": ""}]
    }
    monkeypatch.setattr(
        ev.sweep, "gh_for", lambda d: table({("issue", "list"): issues.get(d.name, [])})
    )
    found = {"carameli": [pr(number=1), pr(number=2)], "devkit": []}
    failures = ev.collect(root, found)
    assert seen == ["pr carameli#1", "pr carameli#2", "issue carameli#9"]
    assert len(failures) == 3


def test_the_evidence_is_placed_under_logs_gate_in_the_worktree(tmp_path):
    source = tmp_path / "ev" / "carameli-pr-1"
    source.mkdir(parents=True)
    (source / "test-failures.log").write_text(SUMMARY, encoding="utf-8")
    tree = tmp_path / "tree"
    tree.mkdir()
    failure = fix_plan.Failure(fix_plan.PR, "carameli", 1, "", "", evidence=str(source))
    placed = ev.place(failure, tree)
    assert placed == tree / "logs" / "gate"
    assert (placed / "test-failures.log").read_text(encoding="utf-8") == SUMMARY
    nested = ev.place(failure, tree, "carameli")
    assert nested == tree / "logs" / "gate" / "carameli"


def test_evidence_already_in_the_worktree_is_left_where_it_is(tmp_path):
    """A refused commit's evidence is written straight into the worktree the fixer
    opens in; copying it onto itself would delete it first."""
    target = tmp_path / "tree" / fix_plan.EVIDENCE_DIR
    target.mkdir(parents=True)
    (target / "pre-commit.log").write_text("x", encoding="utf-8")
    failure = fix_plan.Failure(fix_plan.COMMIT, "carameli", 0, "", "", evidence=str(target))
    assert ev.place(failure, tmp_path / "tree") == target
    assert (target / "pre-commit.log").read_text(encoding="utf-8") == "x"


@pytest.mark.parametrize("evidence", ["", "C:/nowhere/at/all"])
def test_nothing_to_place_places_nothing(tmp_path, evidence):
    failure = fix_plan.Failure(fix_plan.PR, "carameli", 1, "", "", evidence=evidence)
    assert ev.place(failure, tmp_path) is None


# --- a default branch's own gate --------------------------------------------------------


RELEASE_RED = f"FAILED tests/test_new_project.py::{fix_plan.RELEASE_TEST} - bump the constant\n"


def test_one_slot_per_failure_named_for_what_it_is():
    assert ev.evidence_slot(fix_plan.Failure(fix_plan.PR, "carameli", 412, "", "")) == (
        "carameli-pr-412"
    )
    assert ev.evidence_slot(fix_plan.Failure(fix_plan.NIGHTLY, "carameli", 9, "", "")) == (
        "carameli-nightly-9"
    )
    assert ev.evidence_slot(
        fix_plan.Failure(fix_plan.COMMIT, "carameli", 0, "", "", head="agent/i-0919")
    ) == ("carameli-commit-agent-i-0919")
    assert ev.evidence_slot(
        fix_plan.Failure(fix_plan.BRANCH, "devkit", 0, "", "", base="main")
    ) == ("devkit-branch-main")


def test_a_project_red_in_both_local_tiers_keeps_both_runs_output():
    """One upstream session can hold both, and they share a kind and a base."""
    e2e = fix_plan.Failure(fix_plan.LOCAL, "devkit", 0, "", "", base="main", workflow="Local E2E")
    medium = fix_plan.Failure(
        fix_plan.LOCAL, "devkit", 0, "", "", base="main", workflow=fix_plan.MEDIUM_TIER
    )
    assert ev.evidence_slot(e2e) == "devkit-local-main"
    assert ev.evidence_slot(medium) == "devkit-medium-tier-main"
    health = replace(medium, workflow=fix_plan.RUNTIME_HEALTH)
    assert ev.evidence_slot(health) == "devkit-runtime-health-main"
    assert ev.evidence_slot(replace(medium, workflow=fix_plan.DEPLOY)) == "devkit-deploy-main"


def test_the_newest_completed_run_at_the_tip_is_the_branchs_verdict(monkeypatch, tmp_path):
    """An unfinished run for some other commit above it says nothing; the completed one
    at the tip is the verdict."""
    runs = [
        {"databaseId": 3, "status": "in_progress", "conclusion": "", "headSha": "elsewhere"},
        {"databaseId": 2, "status": "completed", "conclusion": "success", "headSha": "fb17a310"},
    ]
    tip_world(monkeypatch, runs)
    assert ev.read_default_branch("devkit", tmp_path, tmp_path / "ev") == (True, None)
    tip_world(monkeypatch, runs[:1])
    assert ev.read_default_branch("devkit", tmp_path, tmp_path / "ev") == (None, None)


def branch_world(monkeypatch, conclusion: str, summary: str, tags: str, earlier=()):
    runs = [
        {
            "databaseId": 55,
            "status": "completed",
            "conclusion": conclusion,
            "headSha": "fb17a310",
            "url": "u/55",
            "workflowName": "PR Gate",
        },
        *earlier,
    ]

    def gh(*args):
        if args[:2] == ("run", "list"):
            return subprocess.CompletedProcess(args, 0, json.dumps(runs), "")
        if args[:2] == ("run", "download"):
            target = Path(args[-1]) / "test-failures"
            target.mkdir(parents=True)
            (target / "test-failures.log").write_text(summary, encoding="utf-8")
            return subprocess.CompletedProcess(args, 0, "", "")
        if "--log-failed" in args:  # asked beside every artifact; this run's names nothing
            return subprocess.CompletedProcess(args, 0, "", "")
        raise AssertionError(f"unexpected {args}")

    monkeypatch.setattr(ev.sweep, "gh_for", lambda _p: gh)

    def git(*args):
        # `rev-parse origin/main` answers the tip; `tag --points-at` answers the tags.
        out = "fb17a310\n" if args[0] == "rev-parse" else tags
        return subprocess.CompletedProcess(args, 0, out, "")

    monkeypatch.setattr(ev.sweep, "git_for", lambda _p: git)
    monkeypatch.setattr(ev.tb, "detect_default_branch", lambda _git, fallback="main": "main")


def test_a_green_default_branch_is_green_and_no_failure(monkeypatch, tmp_path):
    branch_world(monkeypatch, "success", "", "")
    assert ev.read_default_branch("devkit", tmp_path, tmp_path / "ev") == (True, None)


def test_a_red_default_branch_is_a_failure_with_its_run_downloaded(monkeypatch, tmp_path):
    branch_world(monkeypatch, "failure", SUMMARY, "")
    green, failure = ev.read_default_branch("carameli", tmp_path, tmp_path / "ev")
    assert green is False and failure is not None
    assert (failure.kind, failure.project, failure.number) == (fix_plan.BRANCH, "carameli", 0)
    assert (failure.base, failure.sha, failure.run_id) == ("main", "fb17a310", "55")
    assert failure.workflow == "PR Gate" and failure.url == "u/55"
    assert failure.signature == ("tests/test_x.py::test_y",)
    assert Path(failure.evidence) == tmp_path / "ev" / "carameli-branch-main"
    assert failure.green_at == "", "no run read passed"


def test_a_red_default_branch_keeps_the_hooks_its_logs_name(monkeypatch, tmp_path):
    """What lets the direct flow tell formatting from the rest of the pre-commit step."""
    branch_world(monkeypatch, "failure", f"{SUMMARY}\n- hook id: ruff-format\n", "")
    _, failure = ev.read_default_branch("carameli", tmp_path, tmp_path / "ev")
    assert failure.hooks == (("", "ruff-format"),)


def test_a_red_default_branch_says_when_its_gate_last_passed(monkeypatch, tmp_path):
    """430656bd: carameli master passed on 10-19 between the 10-06 lint failure and the
    10-22 one, and the pass could not tell them apart."""
    earlier = [
        {"status": "completed", "conclusion": "failure", "createdAt": "2026-10-20T01:00:00Z"},
        {"status": "completed", "conclusion": "success", "createdAt": "2026-10-19T13:01:11Z"},
        {"status": "completed", "conclusion": "success", "createdAt": "2026-10-19T08:01:13Z"},
    ]
    branch_world(monkeypatch, "failure", SUMMARY, "", earlier)
    _, failure = ev.read_default_branch("carameli", tmp_path, tmp_path / "ev")
    assert failure is not None and failure.green_at == "2026-10-19T13:01:11Z"


def test_the_last_green_is_the_newest_passing_run_or_nothing():
    runs = [
        {"conclusion": "failure", "createdAt": "c"},
        {"conclusion": "SUCCESS", "createdAt": "b"},
        {"conclusion": "success", "createdAt": "a"},
    ]
    assert ev.last_green(runs) == "b"
    assert ev.last_green(runs[:1]) == ""
    assert ev.last_green([]) == ""
    assert ev.last_green([{"conclusion": "success"}]) == "", "a run listed without its time"


def test_a_tagged_release_commits_red_is_green(monkeypatch, tmp_path):
    """The v0.11.23 shape: main's newest gate failed on the newest-tag test and nothing
    else, and the tag now points at that commit -- the release accepted it."""
    branch_world(monkeypatch, "failure", RELEASE_RED, "v0.11.23\n")
    assert ev.read_default_branch("devkit", tmp_path, tmp_path / "ev") == (True, None)


def test_an_untagged_release_commits_red_is_a_failure_for_the_plan_to_skip(monkeypatch, tmp_path):
    branch_world(monkeypatch, "failure", RELEASE_RED, "")
    green, failure = ev.read_default_branch("devkit", tmp_path, tmp_path / "ev")
    assert green is False and failure is not None
    assert fix_plan.is_release_red(failure.signature)


def test_an_unreadable_gate_is_no_verdict(monkeypatch, tmp_path):
    monkeypatch.setattr(ev.sweep, "gh_for", lambda _p: table({}))
    monkeypatch.setattr(ev.sweep, "git_for", lambda _p: lambda *a: None)
    monkeypatch.setattr(ev.tb, "detect_default_branch", lambda _git, fallback="main": "main")
    assert ev.read_default_branch("devkit", tmp_path, tmp_path / "ev") == (None, None)


def test_a_run_that_is_not_at_the_branch_tip_is_no_verdict(monkeypatch, tmp_path):
    """carameli's gate has no push trigger, so its newest run on master was a May run
    four months behind the tip; a session was spent proving it stale."""
    branch_world(monkeypatch, "failure", SUMMARY, "")
    monkeypatch.setattr(
        ev.sweep,
        "git_for",
        lambda _p: lambda *a: subprocess.CompletedProcess(a, 0, "c70f5f7\n", ""),
    )
    assert ev.read_default_branch("carameli", tmp_path, tmp_path / "ev") == (None, None)


def test_reading_a_pr_marks_it_behind_unless_it_conflicts(monkeypatch, tmp_path):
    monkeypatch.setattr(ev.sweep, "gh_for", lambda _p: table({}))
    monkeypatch.setattr(ev.sweep, "git_for", lambda _p: lambda *a: None)
    monkeypatch.setattr(ev, "is_behind", lambda git, base, sha: True)
    plain = ev.read_pr(tmp_path, ev.pr_failure("carameli", pr()), tmp_path / "ev")
    assert plain.behind is True
    conflicted = ev.read_pr(
        tmp_path, ev.pr_failure("carameli", pr(mergeable="CONFLICTING")), tmp_path / "ev"
    )
    assert conflicted.behind is False and fix_plan.CONFLICT in conflicted.signature


def test_a_conflict_git_merges_cleanly_is_read_as_behind_not_conflicted(monkeypatch, tmp_path):
    """#538: GitHub said `CONFLICTING` while `git merge-tree` merged it with origin/main
    cleanly, and a resolver was sent only to record the merge parent."""
    monkeypatch.setattr(ev.sweep, "gh_for", lambda _p: table({}))
    monkeypatch.setattr(ev.sweep, "git_for", lambda _p: lambda *a: None)
    monkeypatch.setattr(ev, "is_behind", lambda git, base, sha: False)
    monkeypatch.setattr(ev, "clean_merge", lambda git, base, sha: "tree1")
    said = pr(mergeable="CONFLICTING", statusCheckRollup=[])
    phantom = ev.read_pr(tmp_path, ev.pr_failure("carameli", said), tmp_path / "ev")
    assert (phantom.behind, phantom.merges_clean) == (True, True)
    assert fix_plan.CONFLICT not in phantom.signature
    monkeypatch.setattr(ev, "clean_merge", lambda git, base, sha: "")
    real = ev.read_pr(tmp_path, ev.pr_failure("carameli", said), tmp_path / "ev")
    assert (real.behind, real.merges_clean, real.signature) == (False, False, (fix_plan.CONFLICT,))


def test_a_pr_github_calls_mergeable_is_never_merged_locally(monkeypatch, tmp_path):
    monkeypatch.setattr(ev.sweep, "gh_for", lambda _p: table({}))
    monkeypatch.setattr(ev.sweep, "git_for", lambda _p: lambda *a: None)
    monkeypatch.setattr(ev, "clean_merge", lambda *a: pytest.fail("only a conflict is checked"))
    plain = ev.read_pr(tmp_path, ev.pr_failure("carameli", pr()), tmp_path / "ev")
    assert plain.merges_clean is False


def test_every_checkout_on_disk_has_its_default_branch_read(monkeypatch, tmp_path):
    (tmp_path / "devkit").mkdir()
    monkeypatch.setattr(ev, "published", lambda _d: True)
    monkeypatch.setattr(ev, "read_default_branch", lambda name, _d, _r: (name == "devkit", None))
    assert ev.collect_default_branches(tmp_path, ["devkit", "missing"]) == {"devkit": (True, None)}


def test_a_checkout_with_no_remote_has_no_default_branch_to_read(monkeypatch, tmp_path):
    """edb610ce: d2r_relay, generated `--no-remote`, read as unread on every pass, and its
    regate filed `regate-failed: ... no git remotes found` for a devkit session to chase.
    A checkout with no `origin` is left out: no verdict, so nothing to re-run."""
    for name in ("devkit", "d2r_relay"):
        (tmp_path / name).mkdir()
    monkeypatch.setattr(ev, "published", lambda d: d.name == "devkit")
    monkeypatch.setattr(ev, "read_default_branch", lambda name, _d, _r: (None, None))
    assert ev.collect_default_branches(tmp_path, ["devkit", "d2r_relay"]) == {
        "devkit": (None, None)
    }


def git_answering(returncode: int, stdout: str):
    return lambda _p: lambda *a: subprocess.CompletedProcess(a, returncode, stdout, "")


def test_published_is_an_origin_with_a_url(monkeypatch, tmp_path):
    monkeypatch.setattr(ev.sweep, "git_for", git_answering(0, "https://github.com/o/r.git\n"))
    assert ev.published(tmp_path)


def test_no_origin_or_an_empty_answer_is_not_published(monkeypatch, tmp_path):
    monkeypatch.setattr(ev.sweep, "git_for", git_answering(2, ""))
    assert not ev.published(tmp_path)
    monkeypatch.setattr(ev.sweep, "git_for", git_answering(0, "\n"))
    assert not ev.published(tmp_path)


def test_a_real_checkout_with_no_remote_is_not_published(tmp_path):
    subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)
    assert not ev.published(tmp_path)


# --- the verdicts that are not verdicts -------------------------------------------------


def tip_world(monkeypatch, runs: list[dict], tip: str = "fb17a310"):
    monkeypatch.setattr(ev.sweep, "gh_for", lambda _p: table({("run", "list"): runs}))
    monkeypatch.setattr(
        ev.sweep,
        "git_for",
        lambda _p: lambda *a: subprocess.CompletedProcess(a, 0, f"{tip}\n", ""),
    )
    monkeypatch.setattr(ev.tb, "detect_default_branch", lambda _git, fallback="main": "main")


RED_AT_TIP = [
    {"databaseId": 7, "status": "completed", "conclusion": "failure", "headSha": "fb17a310"}
]
LINT_JOB = {
    "name": "Lint",
    "conclusion": "failure",
    "steps": [
        {"name": "Set up job", "conclusion": "success"},
        {"name": "Lint", "conclusion": "failure"},
    ],
}


def test_a_red_branch_gh_could_not_read_is_unread_not_blind(monkeypatch, tmp_path):
    """6a7d386f: carameli's PR Gate run 39800864308 was red on `Lint / Lint` with its
    lint artifact up, and every read of it failed in the 15:30 pass: the empty
    signature was escalated as blind-evidence with no session sent at it."""
    tip_world(monkeypatch, RED_AT_TIP)
    green, failure = ev.read_default_branch("carameli", tmp_path, tmp_path / "ev")
    assert green is False and failure is not None
    assert failure.unread and failure.signature == ()
    assert fix_plan.plan([failure], "", ())[0].action == fix_plan.SKIP


def test_a_red_branch_whose_jobs_answer_when_asked_again_is_signed_by_them(monkeypatch, tmp_path):
    """A read that failed once and answered the second time is evidence, not unread."""
    tip_world(monkeypatch, RED_AT_TIP)
    gh = ev.sweep.gh_for(tmp_path)
    asked = {"jobs": 0}

    def flaky(*args):
        if args[:2] == ("run", "view") and "--json" in args:
            asked["jobs"] += 1
            if asked["jobs"] > 1:
                return subprocess.CompletedProcess(args, 0, json.dumps({"jobs": [LINT_JOB]}), "")
        return gh(*args)

    monkeypatch.setattr(ev.sweep, "gh_for", lambda _p: flaky)
    _green, failure = ev.read_default_branch("carameli", tmp_path, tmp_path / "ev")
    assert failure is not None and not failure.unread
    assert failure.signature == ("Lint / Lint",)


def test_a_red_pr_gh_could_not_read_is_unread_unless_it_conflicts(monkeypatch, tmp_path):
    monkeypatch.setattr(ev.sweep, "gh_for", lambda _p: table({("run", "list"): RED_AT_TIP}))
    pr_at = ev.pr_failure("carameli", pr(headRefOid="fb17a310"))
    failure = ev.read_pr(tmp_path, pr_at, tmp_path / "ev")
    assert failure.unread and failure.signature == ()
    conflicted = replace(pr_at, reason=fix_plan.CONFLICT)
    failure = ev.read_pr(tmp_path, conflicted, tmp_path / "ev")
    assert not failure.unread, "a conflict is decided without the gate"


def test_a_gate_still_running_at_the_tip_is_running_not_unreadable(monkeypatch, tmp_path):
    """Every pass in the minutes after a merge to devkit main read the newest *completed*
    run, found it at the previous sha, said "could not be read" and held every project
    fixer behind a gate that was merely running."""
    runs = [
        {"databaseId": 3, "status": "in_progress", "conclusion": "", "headSha": "fb17a310"},
        {"databaseId": 2, "status": "completed", "conclusion": "success", "headSha": "older"},
    ]
    tip_world(monkeypatch, runs)
    assert ev.read_default_branch("devkit", tmp_path, tmp_path / "ev") == (fix_plan.RUNNING, None)


def test_a_red_under_a_running_tip_is_that_red(monkeypatch, tmp_path):
    """The tip of a busy branch is nearly always running, so a red read at the tip alone
    reached no fixer until merging stopped."""
    running = {"databaseId": 3, "status": "queued", "conclusion": "", "headSha": "fb17a310"}
    cancelled = {
        "databaseId": 2,
        "status": "completed",
        "conclusion": "cancelled",
        "headSha": "b",
    }
    red = {"databaseId": 7, "status": "completed", "conclusion": "failure", "headSha": "a"}
    routes = {("run", "list"): [running, cancelled, red], ("run", "view"): {"jobs": [LINT_JOB]}}
    monkeypatch.setattr(ev.sweep, "gh_for", lambda _p: table(routes))
    tip = subprocess.CompletedProcess([], 0, "fb17a310\n", "")
    monkeypatch.setattr(ev.sweep, "git_for", lambda _p: lambda *a: tip)
    monkeypatch.setattr(ev.tb, "detect_default_branch", lambda _git, fallback="main": "main")
    green, failure = ev.read_default_branch("devkit", tmp_path, tmp_path / "ev")
    assert green is False and failure is not None
    assert (failure.sha, failure.run_id, failure.tip_running) == ("a", "7", True)


def test_the_run_that_last_judged_the_branch_decides_what_a_running_tip_inherits():
    def run(conclusion, status="completed"):
        return {"conclusion": conclusion, "status": status}

    running, red, passed = run("", "in_progress"), run("failure"), run("success")
    assert ev.red_behind([running, red, passed]) is red
    assert ev.red_behind([running, run("cancelled"), red]) is red
    assert ev.red_behind([running, passed, red]) == {}, "a later commit passed"
    assert ev.red_behind([running]) == {} == ev.red_behind([])


def test_a_cancelled_run_at_the_tip_is_no_verdict_rather_than_red(monkeypatch, tmp_path):
    """Anything but success read as red, so a cancelled run became a devkit session sent
    at an empty signature."""
    runs = [
        {"databaseId": 3, "status": "completed", "conclusion": "cancelled", "headSha": "fb17a310"}
    ]
    tip_world(monkeypatch, runs)
    assert ev.read_default_branch("devkit", tmp_path, tmp_path / "ev") == (None, None)


def test_the_default_branch_runs_are_the_listed_dicts_newest_first_or_nothing():
    runs = [{"databaseId": 3, "status": "in_progress"}, "junk", {"databaseId": 2}]
    assert ev.default_branch_runs(table({("run", "list"): runs}), "main") == [runs[0], runs[2]]
    assert ev.default_branch_runs(table({}), "main") == []
    assert ev.default_branch_runs(table({("run", "list"): {"not": "a list"}}), "main") == []


def test_the_default_branch_runs_read_as_many_as_asked():
    asked = []

    def gh(*args):
        asked.append(args)
        return subprocess.CompletedProcess(args, 0, "[]", "")

    ev.default_branch_runs(gh, "main")
    ev.default_branch_runs(gh, "main", limit=7)
    assert [a[a.index("--limit") + 1] for a in asked] == [str(ev.RUN_LIMIT), "7"]


def test_the_runs_behind_failing_checks_are_read_off_the_rollup():
    rollup = [
        {"conclusion": "FAILURE", "detailsUrl": "https://github.com/x/y/actions/runs/91/job/5"},
        {"conclusion": "SUCCESS", "detailsUrl": "https://github.com/x/y/actions/runs/92/job/6"},
        {"state": "FAILURE", "targetUrl": "https://github.com/x/y/actions/runs/93/job/7"},
        {"conclusion": "FAILURE", "detailsUrl": "https://github.com/x/y/actions/runs/91/job/8"},
        {"conclusion": "FAILURE", "detailsUrl": "https://example.com/not-a-run"},
        "junk",
    ]
    assert ev.run_ids_from_rollup(rollup) == ("91", "93")
    assert ev.run_ids_from_rollup(None) == ()
    assert ev.pr_failure("carameli", pr(statusCheckRollup=rollup)).check_runs == ("91", "93")


def test_failing_checks_no_actions_run_is_behind_are_named_with_their_details_url():
    """c5153bba: personal-website's Cloudflare `Workers Builds` check had no run `gh`
    could read, and its fixer was told only that no artifact came down."""
    cloudflare = "https://dash.cloudflare.com/abc/workers/services/view/site/builds/1"
    rollup = [
        {"name": "Workers Builds: site", "conclusion": "FAILURE", "detailsUrl": cloudflare},
        {"name": "Workers Builds: site", "conclusion": "FAILURE", "detailsUrl": cloudflare},
        {
            "name": "Tests",
            "conclusion": "FAILURE",
            "detailsUrl": "https://github.com/x/y/actions/runs/91/job/5",
        },
        {"name": "Preview", "conclusion": "SUCCESS", "detailsUrl": "https://vercel.com/x"},
        {"context": "ci/legacy", "state": "ERROR", "targetUrl": ""},
        "junk",
    ]
    expected = (("Workers Builds: site", cloudflare), ("ci/legacy", ""))
    assert ev.outside_checks(rollup) == expected
    assert ev.outside_checks(None) == ()
    assert ev.pr_failure("site", pr(statusCheckRollup=rollup)).outside_checks == expected


def test_a_failing_check_from_another_workflow_is_its_own_evidence(monkeypatch, tmp_path):
    """Three of nine ledger entries were "no artifact and no failed step named": the
    gate workflow's run list had nothing at the sha because the failing check belonged
    to another workflow, and a session was sent blind at a run the rollup named."""
    rollup = [
        {"conclusion": "FAILURE", "detailsUrl": "https://github.com/x/y/actions/runs/91/job/5"}
    ]
    downloaded = []

    def gh(*args):
        if args[:2] == ("run", "list"):
            return subprocess.CompletedProcess(args, 0, "[]", "")
        if args[:2] == ("run", "download"):
            downloaded.append(args[2])
            target = Path(args[-1]) / "test-failures"
            target.mkdir(parents=True)
            (target / "test-failures.log").write_text(SUMMARY, encoding="utf-8")
            return subprocess.CompletedProcess(args, 0, "", "")
        if "--log-failed" in args:  # asked beside every artifact; this run's names nothing
            return subprocess.CompletedProcess(args, 0, "", "")
        raise AssertionError(f"unexpected {args}")

    monkeypatch.setattr(ev.sweep, "gh_for", lambda _p: gh)
    monkeypatch.setattr(ev, "is_behind", lambda git, base, sha: False)
    failure = ev.read_pr(
        tmp_path, ev.pr_failure("carameli", pr(statusCheckRollup=rollup)), tmp_path / "ev"
    )
    assert downloaded == ["91"]
    assert failure.run_id == "91" and failure.signature == ("tests/test_x.py::test_y",)
    assert Path(failure.evidence) == tmp_path / "ev" / "carameli-pr-412"


# bb6fdcee: PR #760's run 43092636831 uploaded `test-failures` (38 KB), but `gh` answered
# HTTP 502 for the download and for `--log-failed`, and its fixer was told "No artifact
# came down from the run" with nothing but the red job's name to go on.
ARTIFACTS = ("api", "repos/{owner}/{repo}/actions/runs/7/artifacts")
UPLOADED = {"artifacts": [{"name": "test-failures", "expired": False}]}


def test_a_failed_download_is_tried_again_before_it_counts(tmp_path):
    tries: list[str] = []

    def gh(*args):
        if args[:2] == ("run", "download"):
            tries.append("download")
            if len(tries) == 2:
                (Path(args[args.index("-D") + 1]) / "test-failures.log").write_text(
                    SUMMARY, encoding="utf-8"
                )
            return subprocess.CompletedProcess(args, 0 if len(tries) == 2 else 1, "", "502")
        return subprocess.CompletedProcess(args, 1, "", "no")

    assert ev.run_evidence(gh, "7", tmp_path / "e") == ([SUMMARY], [])
    assert tries == ["download", "download"]
    assert not ev.unfetched(tmp_path / "e")


def test_uploaded_artifacts_that_will_not_come_down_are_unfetched(tmp_path):
    jobs = [{"name": "Tests", "conclusion": "failure", "steps": []}]
    failed_log = ("run", "view", "7", "--log-failed")
    gh = table({("run", "view", "7"): {"jobs": jobs}, failed_log: "", ARTIFACTS: UPLOADED})
    assert ev.run_evidence(gh, "7", tmp_path / "e") == ([], jobs)
    assert ev.unfetched(tmp_path / "e"), "the run has evidence this pass could not read"
    assert ev.junit_report.read_artifacts(tmp_path / "e") == [], "the note is not evidence"


def test_a_run_that_uploaded_nothing_or_only_expired_artifacts_is_not_unfetched(tmp_path):
    for listed in ({"artifacts": []}, {"artifacts": [{"name": "x", "expired": True}]}):
        ev.run_evidence(table({ARTIFACTS: listed}), "7", tmp_path / "e")
        assert not ev.unfetched(tmp_path / "e"), listed
    ev.run_evidence(table({}), "7", tmp_path / "e")
    assert not ev.unfetched(tmp_path / "e"), "a listing gh could not give proves nothing missed"


def test_a_pr_whose_evidence_would_not_come_down_waits_for_the_next_pass(tmp_path):
    jobs = [{"name": "Tests", "conclusion": "failure", "steps": [], "databaseId": 3}]
    runs = [{"databaseId": 7, "headSha": "sha1"}]
    answers = {
        ("run", "list"): runs,
        ("run", "view", "7"): {"jobs": jobs},
        ("run", "view", "7", "--log-failed"): "",
        ARTIFACTS: UPLOADED,
    }
    held = _read_pr_with(tmp_path, answers)
    assert held.unread and held.signature, "named by its job alone, and still held"
    named = _read_pr_with(tmp_path, {**answers, ("run", "view", "7", "--log-failed"): SUMMARY})
    assert not named.unread, "the failed log named the test, so the fixer is not blind"


def test_only_unfetched_evidence_with_nothing_named_holds_the_failure(tmp_path):
    dest = tmp_path / "e"
    dest.mkdir()
    gh = table({ARTIFACTS: UPLOADED})
    assert ev.download(gh, "7", dest) is False
    assert ev.held_unfetched(dest, []), "uploaded, not fetched, and nothing names a test"
    assert not ev.held_unfetched(dest, [SUMMARY]), "the failed log named it: not blind"
    assert ev.settle_unread(gh, ["7"], False, [], ("Tests",), dest) == (("Tests",), True)
    assert ev.settle_unread(gh, ["7"], True, [], ("Tests",), dest)[1] is False, (
        "a conflict is read from git, not from the run"
    )
    assert not ev.held_unfetched(tmp_path / "never-read", [])


def _read_pr_with(tmp_path: Path, answers: dict) -> fix_plan.Failure:
    gh = table(answers)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ev.sweep, "gh_for", lambda _p: gh)
        return ev.read_pr(tmp_path, ev.pr_failure("devkit", pr()), tmp_path / "ev")


def test_no_failed_log_saves_nothing(tmp_path):
    ev.run_evidence(table({}), "7", tmp_path / "e")
    assert not (tmp_path / "e" / ev.FAILED_LOG).exists()
