"""`scripts/fix_revert.py`: the pure half, then real git in throwaway repositories.

The property of the second half is what a revert does to a tree, and to a later pass
reading it, which a faked git could only assert about itself. `gh` is replaced: what it
would say is the input here.
"""

from __future__ import annotations

import datetime as _dt
import json
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import fix_cycle
import fix_findings
import fix_loop
import fix_plan
import fix_revert
import red_seen
import ship_intent

NOW = _dt.datetime(2026, 11, 6, 12, 0, tzinfo=_dt.UTC)
SIG = ("tests/test_x.py::test_y",)
TESTS = frozenset({"Tests"})
LINT = frozenset({"Lint"})
PASSED: frozenset[str] = frozenset()


def commit(sha: str, subject: str = "Add a thing (#1)", when: float = 0.0, author: str = "t"):
    return fix_revert.Commit(sha, subject, when, author=author)


def red(**fields) -> fix_plan.Failure:
    base = {
        "kind": fix_plan.BRANCH,
        "project": "roguelike",
        "number": 0,
        "title": "PR Gate red on main",
        "url": "u",
        "base": "main",
        "sha": "tip",
        "run_id": "9",
        "workflow": "PR Gate",
        "signature": SIG,
    }
    return fix_plan.Failure(**{**base, **fields})


def run(sha: str, conclusion: str, status: str = "completed", run_id: int = 1) -> dict:
    return {"headSha": sha, "conclusion": conclusion, "status": status, "databaseId": run_id}


def job(name: str = "Tests", conclusion: str = "failure", step: str = "Application suite") -> dict:
    return {
        "name": name,
        "conclusion": conclusion,
        "steps": [{"name": step, "conclusion": conclusion}],
    }


# --- the pure half -----------------------------------------------------------------


def test_a_log_record_is_a_commit_with_its_author_and_trailer():
    log = (
        "aaa\x1fp1\x1f100\x1ft\x1fAdd a thing (#1)\x1fAdd a thing\n\nBecause.\n\x1e\n"
        "bbb\x1fp1 p2\x1f200\x1fgithub-actions[bot]\x1fMerge #2\x1f\x1e\n"
        "ccc\x1fp1\x1f300\x1ft\x1fLand it again\x1fLand it\n\nReland-of: aaa\nCloses #4\n\x1e\n"
        "not a commit\n"
    )
    assert fix_revert.parse_log(log) == [
        fix_revert.Commit("aaa", "Add a thing (#1)", 100.0, False, "t"),
        fix_revert.Commit("bbb", "Merge #2", 200.0, True, "github-actions[bot]"),
        fix_revert.Commit("ccc", "Land it again", 300.0, False, "t", "aaa"),
    ]


def test_only_success_and_failure_judge_a_commit():
    """D1: a run cancelled, timed out or never started said nothing about the commit."""
    runs = [
        run("a", "success", run_id=3),
        run("a", "failure", run_id=2),
        run("b", "failure", run_id=4),
        run("c", "", "in_progress"),
        run("d", "cancelled"),
        run("e", "startup_failure"),
        run("f", "timed_out"),
    ]
    assert fix_revert.judged_runs(runs) == {"a": (True, "3"), "b": (False, "4")}


def test_a_failing_job_is_one_that_failed_on_something_the_repo_did():
    assert fix_revert.failed_jobs([job("Tests"), job("Lint", "success")]) == TESTS
    assert fix_revert.failed_jobs([job("Tests", "timed_out")]) == PASSED
    assert fix_revert.failed_jobs([job("Tests", "cancelled")]) == PASSED
    assert fix_revert.failed_jobs([job("Tests", step="Set up job")]) == PASSED
    # A job GitHub refused over billing, or never gave a runner, ran no step.
    assert fix_revert.failed_jobs([{"name": "Tests", "conclusion": "failure", "steps": []}]) == (
        PASSED
    )


def test_a_job_red_only_in_its_checkout_failed_on_the_network_not_the_repo():
    """personal-website's run 50486206525 failed `Run actions/checkout@v7` on "Failed to
    connect to github.com port 443", and the pass reverted #60 for it (adbeb045)."""
    assert fix_revert.failed_jobs([job("Tests", step="Run actions/checkout@v7")]) == PASSED
    assert not fix_revert.revertible(red(signature=("Tests / Run actions/checkout@v7",)))
    assert fix_revert.failed_jobs([job("Tests", step="Run pytest")]) == TESTS


def test_the_red_range_runs_from_after_green_to_the_oldest_overlap():
    """Commits with no verdict may be the cause: the first failed run saw them all."""
    commits = [commit(sha) for sha in "abcde"]
    verdicts = {"c": TESTS, "e": TESTS}
    assert fix_revert.red_range(commits, verdicts, TESTS) == commits[:3]


def test_a_release_red_on_the_tips_job_is_not_the_culprit():
    """D1: `[Release vX, Y]` reverted the release and left Y on main for good."""
    release = commit("r", "Release v0.11.84 (#742)")
    culprit = commit("y", "Break the suite (#743)")
    verdicts = {"r": TESTS, "y": TESTS}
    assert fix_revert.red_range([release, culprit], verdicts, TESTS) == [release, culprit]
    assert fix_revert.candidates([release, culprit]) == [culprit]


def test_a_commit_that_failed_other_jobs_clears_itself_and_what_came_before():
    """D1: it ran the tip's jobs clean, so this red is not its."""
    commits = [commit(sha) for sha in "abc"]
    assert fix_revert.red_range(commits, {"b": LINT, "c": TESTS}, TESTS) == commits[2:]


def test_a_commit_the_gate_passed_ends_the_range_below_it():
    """`green` lagging must not widen a revert to work the gate has already passed."""
    commits = [commit(sha) for sha in "abcde"]
    verdicts = {"b": PASSED, "d": TESTS}
    assert fix_revert.red_range(commits, verdicts, TESTS) == commits[2:4]


def test_nothing_matching_the_tip_is_no_range():
    commits = [commit(sha) for sha in "abc"]
    assert fix_revert.red_range(commits, {"a": TESTS, "c": PASSED}, TESTS) == []
    assert fix_revert.red_range(commits, {}, TESTS) == []
    assert fix_revert.red_range(commits, {"a": TESTS}, PASSED) == []
    assert fix_revert.red_range([], {"a": TESTS}, TESTS) == []


X, Y = "tests/test_x.py::test_x", "tests/test_y.py::test_y"


def test_a_failure_a_later_commit_adds_inside_a_red_job_widens_the_range_to_it():
    """7af7392e: `a` turned Tests red, `c` added `Y` inside the same red job, and the
    tip fails both. Reverting `a` alone left the tip red on `Y`."""
    commits = [commit(sha) for sha in "abcd"]
    verdicts = {"a": TESTS, "c": TESTS, "d": TESTS}
    named = {"a": frozenset({X}), "c": frozenset({X, Y}), "d": frozenset({X, Y})}
    tip = frozenset({X, Y})
    assert fix_revert.red_range(commits, verdicts, TESTS, named, tip) == commits[:3]
    # Without the finer evidence the range is the job-level one, as before.
    assert fix_revert.red_range(commits, verdicts, TESTS) == commits[:1]


def test_a_tip_entry_already_on_the_first_red_commit_widens_nothing():
    commits = [commit(sha) for sha in "abc"]
    verdicts = {"a": TESTS, "c": TESTS}
    named = {"a": frozenset({X, Y}), "c": frozenset({X, Y})}
    assert fix_revert.red_range(commits, verdicts, TESTS, named, frozenset({X, Y})) == commits[:1]


def test_an_entry_a_release_first_shows_is_placed_on_the_commit_after_it():
    """A release is never the culprit, the same as at job level."""
    commits = [commit("a"), commit("r", "Release v1.2.3"), commit("c"), commit("d")]
    verdicts = {"a": TESTS, "r": TESTS, "c": TESTS, "d": TESTS}
    named = {"a": frozenset({X}), "r": frozenset({X, Y}), "c": frozenset({X, Y})}
    assert fix_revert.red_range(commits, verdicts, TESTS, named, frozenset({X, Y})) == commits[:3]


def test_an_entry_from_before_a_cleared_commit_does_not_reach_back():
    """A commit that ran the tip's jobs clean still clears what came before it."""
    commits = [commit(sha) for sha in "abcd"]
    verdicts = {"a": TESTS, "b": PASSED, "c": TESTS, "d": TESTS}
    named = {"a": frozenset({Y}), "c": frozenset({X}), "d": frozenset({X, Y})}
    assert fix_revert.red_range(commits, verdicts, TESTS, named, frozenset({X, Y})) == commits[2:]


def test_a_range_is_not_overdue_before_the_grace_runs_out():
    assert fix_revert.RED_GRACE == _dt.timedelta(minutes=20)
    assert not fix_revert.overdue(NOW, NOW + _dt.timedelta(minutes=19))
    assert fix_revert.overdue(NOW, NOW + _dt.timedelta(minutes=20))


def test_a_fixer_at_the_red_holds_it_to_the_ceiling_and_no_further():
    assert fix_revert.RED_CEILING == _dt.timedelta(minutes=45)
    assert not fix_revert.overdue(NOW, NOW + _dt.timedelta(minutes=44), fixing=True)
    assert fix_revert.overdue(NOW, NOW + _dt.timedelta(minutes=45), fixing=True)


def test_only_tidys_own_commit_is_exempt_not_its_prefix():
    """D4: a session's `Tidy: drop the helper` is ordinary work."""
    keep = commit("a", "Add a thing (#1)")
    session = commit("b", "Tidy: drop the helper (#2)")
    borrowed = commit("c", fix_revert.TIDY_SUBJECT)
    tidy = commit("d", fix_revert.TIDY_SUBJECT, author=fix_revert.TIDY_AUTHOR)
    undone = commit("e", 'Revert "Add a thing (#1)"')
    release = commit("f", "Release v1.2.3")
    named = fix_revert.candidates([keep, session, borrowed, tidy, undone, release])
    assert named == [keep, session, borrowed]
    assert fix_revert.TIDY_SUBJECT == "Tidy: formatters, baselines and mirrors"
    assert fix_revert.TIDY_AUTHOR == "github-actions[bot]"


@pytest.mark.parametrize(
    "fields",
    [
        {"unread": True},
        {"lost_runs": ("9",)},
        {"signature": ()},
        {"signature": (fix_plan.CONFLICT,)},
        {"signature": (f"Tests {fix_plan.UNSTARTED}",)},
        {"signature": ("Tests / Set up job",)},
        {"signature": (f"Tests / {fix_plan.NO_BILLING}",)},
        {"signature": (f"tests/test_x.py::{fix_plan.RELEASE_TEST}",)},
        {"signature": ("Lint + hook-script tests / Format",)},
        {
            "signature": ("Pre-commit gate / Run every hook over the whole repo",),
            "hooks": (("Pre-commit gate", "ruff-format"),),
        },
        {"kind": fix_plan.LOCAL},
    ],
)
def test_red_that_says_nothing_about_a_commit_reverts_nothing(fields):
    """An outage or a bill must not take a day's merges off the branch."""
    assert not fix_revert.revertible(red(**fields))


def test_a_test_failure_says_something_about_a_commit():
    assert fix_revert.revertible(red())
    assert not fix_revert.revertible(red(tip_running=True)), "the fix may be what is running"


def test_a_red_the_harness_explains_reverts_none_of_the_project_s_commits():
    """4de3ca5f: agent-terminal, red on the vendored manifest test a release had not
    delivered, was held behind the harness for days, and its growing range was filed
    `revert-range-long` again on every pass."""
    vendored = "scripts/hooks/tests/test_repo_contract.py::test_manifest_has_no_unknown_keys"
    assert not fix_revert.revertible(red(signature=(vendored, "tests/test_x.py::test_y")))
    assert fix_revert.revertible(red(signature=("tests/test_x.py::test_y",)))


def test_a_tidy_red_past_its_grace_is_eligible_like_any_other():
    """D5: tidy cannot land `.github/workflows`, so someone else has to."""
    formatting = red(signature=("Lint + hook-script tests / Format",), tidy_lapsed=True)
    assert fix_revert.revertible(formatting)


def test_the_reland_task_is_toml_and_says_what_to_do():
    """A subject can hold a quote or a backslash, and the queue reads this with `tomllib`."""
    one = commit("abc1234def", 'Fix "the" C:\\path (#3)')
    task = tomllib.loads(fix_revert.reland_task(one, red()))
    assert task["when"] == "merged"
    prompt = task["agent"]
    assert one.sha in prompt and one.subject in prompt and SIG[0] in prompt
    assert "land it again" in prompt and "PR Gate" in prompt
    assert f"Reland-of: {one.sha}" in prompt, "D4: what ends the cycle at one"
    assert 'when = "adopted:' in prompt, "edbd9812: what a vendored fix waits on"
    assert one.task == Path(".devkit-queue") / "reland-abc1234.toml"


def test_a_long_signature_is_cut_in_the_prompt():
    sig = tuple(f"tests/test_{n}.py::t" for n in range(fix_revert.RELAND_SHOWN + 3))
    task = tomllib.loads(fix_revert.reland_task(commit("a"), red(signature=sig)))
    assert "(+3 more)" in task["agent"]


def test_the_reland_task_carries_every_failure_and_the_run_so_it_is_not_landed_red():
    """The re-landing session sees nothing else of the red: an id it was not told of, or a
    run it cannot find, lands the same work red again."""
    sig = tuple(f"tests/test_{n}.py::t" for n in range(9))
    failure = red(signature=sig, url="https://github.com/o/r/actions/runs/9")
    prompt = tomllib.loads(fix_revert.reland_task(commit("a"), failure))["agent"]
    assert all(ident in prompt for ident in sig) and "more)" not in prompt
    assert failure.url in prompt and "gh run view 9 --log-failed" in prompt
    assert "git show a" in prompt and "Do not land it unchanged" in prompt
    waited = fix_revert.reland_task(commit("a"), failure, _dt.timedelta(minutes=45))
    assert "45 minutes" in tomllib.loads(waited)["agent"]
    assert "20 minutes" in fix_revert.revert_intent(commit("a"), failure)


def test_split_failure_sorts_the_ids_by_the_files_the_commit_touched():
    sig = (
        "tests/test_land.py::test_x",
        "lint scripts/land.py",
        "scripts/fix_release.py::y",
        "tests/test_fix_prompts.py::test_z",
    )
    mine, others = fix_revert.split_failure(sig, frozenset({"scripts/land.py"}))
    assert mine == ("tests/test_land.py::test_x", "lint scripts/land.py")
    assert others == ("scripts/fix_release.py::y", "tests/test_fix_prompts.py::test_z")
    assert fix_revert.split_failure(sig, frozenset()) == ((), sig)


def test_a_reland_names_its_own_share_of_a_shared_red_run_apart():
    """0b2a2c28: a re-land was credited with #861's and #864's failures from the same run,
    and splitting its share from the range's took several turns."""
    sig = ("tests/test_land.py::test_x", "tests/test_fix_prompts.py::test_z")
    task = fix_revert.reland_task(
        commit("a"), red(signature=sig), paths=frozenset({"scripts/land.py"})
    )
    prompt = tomllib.loads(task)["agent"]
    assert "files that commit touched: tests/test_land.py::test_x." in prompt
    assert "likely other commits' of the range" in prompt and sig[1] in prompt
    alone = tomllib.loads(fix_revert.reland_task(commit("a"), red(signature=sig)))["agent"]
    assert f"The failure: {', '.join(sig)}." in alone


def test_a_commit_of_task_files_alone_is_queue_only():
    """5d5a12c1: f5e0fac deleted one task file, was reverted for an E2E red, and brought it back."""
    assert fix_revert.queue_only(frozenset({".devkit-queue/reland-d74c7ea.toml"}))
    assert not fix_revert.queue_only(frozenset({".devkit-queue/a.toml", "app.py"}))
    assert not fix_revert.queue_only(frozenset({"docs/.devkit-queue.md"}))
    assert not fix_revert.queue_only(frozenset()), "git could not say"


def test_green_jobs_are_the_jobs_a_run_concluded_success():
    jobs = [job("Tests", "success"), job("E2E", "skipped"), job("Lint", "failure")]
    assert fix_revert.green_jobs(jobs) == {"Tests"}


def test_ever_green_reads_only_the_newest_passed_runs_and_says_when_it_cannot():
    jobs = {"1": [job("Tests", "success")], "2": [job("E2E", "success")], "3": []}

    def gh(*args):
        listed = jobs.get(args[2])
        if listed is None:
            return subprocess.CompletedProcess(args, 1, "", "HTTP 502")
        return subprocess.CompletedProcess(args, 0, json.dumps({"jobs": listed}), "")

    judged = {"c": (True, "1"), "b": (False, "9"), "a": (True, "2")}
    assert fix_revert.ever_green(gh, judged) == {"Tests", "E2E"}
    assert fix_revert.ever_green(gh, {}) == frozenset()
    assert fix_revert.ever_green(gh, {"x": (True, "404")}) is None
    many = {str(n): (True, "3") for n in range(fix_revert.GREEN_RUNS_READ)} | {"z": (True, "1")}
    assert fix_revert.ever_green(gh, many) == frozenset(), "past the newest few, unread"


def test_each_chosen_commit_carries_what_was_red_before_it():
    commits = [commit("a"), commit("b"), commit("c")]
    named = {"a": frozenset({X}), "c": frozenset({X, Y})}
    chosen = fix_revert.with_red_before(commits, commits[1:], named)
    assert [c.red_before for c in chosen] == [{X}, {X}]
    assert fix_revert.with_red_before(commits, commits[:1], named)[0].red_before == frozenset()


def test_a_reland_is_told_what_was_red_before_its_commit_apart():
    """69230cf4: five of eight ids a re-land was told were its own failed on main after the
    revert too."""
    sig = ("tests/test_land.py::test_x", "tests/test_land.py::test_old")
    one = fix_revert.Commit("a", "Add", 0.0, red_before=frozenset({sig[1]}))
    task = fix_revert.reland_task(one, red(signature=sig), paths=frozenset({"scripts/land.py"}))
    prompt = tomllib.loads(task)["agent"]
    assert "files that commit touched: tests/test_land.py::test_x." in prompt
    assert (
        f"before this one landed, so not its doing, though the re-land must not land on top of it red: {sig[1]}."
        in prompt
    )
    every = fix_revert.Commit("a", "Add", 0.0, red_before=frozenset(sig))
    alone = tomllib.loads(fix_revert.reland_task(every, red(signature=sig)))["agent"]
    assert "The failure:" not in alone and "not its doing" in alone


def test_the_revert_is_staged_and_a_merge_commit_names_its_mainline():
    assert fix_revert.revert_argv(commit("a")) == ["git", "revert", "--no-commit", "a"]
    merged = fix_revert.Commit("b", "Merge", 0.0, merge=True)
    assert fix_revert.revert_argv(merged) == ["git", "revert", "--no-commit", "-m", "1", "b"]


def test_the_revert_intent_is_an_intent_the_ship_task_can_read():
    one = commit("abc1234def", "Add a thing (#1)")
    subject, body = ship_intent.parse_intent(fix_revert.revert_intent(one, red()))
    assert subject == 'Revert "Add a thing (#1)"'
    assert ".devkit-queue/reland-abc1234.toml" in body and SIG[0] in body
    assert not ship_intent.asks_hold(body), "a held revert would leave the branch red"


def test_the_revert_intent_of_a_re_land_queues_nothing():
    one = fix_revert.Commit("abc1234def", "Land it", 0.0, reland_of="fff")
    _, body = ship_intent.parse_intent(fix_revert.revert_intent(one, red()))
    assert "`fff`" in body and "nothing is queued" in body and ".devkit-queue" not in body


# --- real git ----------------------------------------------------------------------


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return done.stdout.strip()


def _config(repo: Path) -> None:
    settings = {
        "user.email": "t@t",
        "user.name": "t",
        "commit.gpgsign": "false",
        "core.hooksPath": (repo.parent / "no-hooks").as_posix(),
        "core.autocrlf": "false",
    }
    for key, value in settings.items():
        _git(repo, "config", key, value)


def _template(where: Path) -> Path:
    """`where`, holding the repositories every `World` starts from, built on the first call.

    Copied rather than built per test, and the author is the origin's own work tree, so its
    commits need no push: on Windows a push costs half a second and the setup fifteen git
    calls, in a medium tier that kept passing its 45-minute ceiling (2026-12-23).
    """
    if where.is_dir():
        return where
    origin, author, checkout = where / "o.git", where / "author", where / "checkout"
    author.mkdir(parents=True)
    _git(where, "init", "--bare", "-b", "main", str(origin))
    _config(origin)
    # A bare repository refuses a work tree, and one that is not refuses a push to the
    # branch it has checked out.
    _git(origin, "config", "core.bare", "false")
    _git(origin, "config", "receive.denyCurrentBranch", "ignore")
    # Itself, for the tests that push some other branch from the author.
    _git(origin, "remote", "add", "origin", "../o.git")
    (author / ".git").write_text("gitdir: ../o.git\n", encoding="utf-8", newline="\n")
    (author / ".gitignore").write_text(".claude/worktrees/\nlogs/\n", encoding="utf-8")
    (author / "a.txt").write_text("one\n", encoding="utf-8", newline="\n")
    _git(author, "add", ".")
    _git(author, "commit", "-m", "base")
    _git(author, "branch", "green")
    _git(where, "-c", "core.autocrlf=false", "clone", origin.as_posix(), str(checkout))
    _config(checkout)
    _git(checkout, "remote", "set-head", "origin", "main")
    return where


class World:
    """An origin, an author committing to it, and the checkout the pass works from."""

    def __init__(self, tmp: Path, monkeypatch) -> None:
        self.tmp = tmp
        self.origin, self.author = tmp / "o.git", tmp / "author"
        self.root = tmp / "ws"
        self.checkout = self.root / "roguelike"
        self.pulls: dict[str, list] = {}
        self.runs: list[dict] = []
        self.jobs: dict[str, list[dict]] = {}
        self.logs: dict[str, str] = {}
        self.gh_fails = False
        self.view_fails = False
        self.started = _dt.datetime.now(_dt.UTC)
        made = _template(tmp.parent / "fix-revert-template")
        shutil.copytree(made / "o.git", self.origin)
        shutil.copytree(made / "author", self.author)
        shutil.copytree(made / "checkout", self.checkout)
        config = self.checkout / ".git" / "config"
        told, there = config.read_text(encoding="utf-8"), (made / "o.git").as_posix()
        assert there in told, "the clone names its origin some other way: it would be shared"
        config.write_text(
            told.replace(there, self.origin.as_posix()), encoding="utf-8", newline="\n"
        )
        self.passes((self.origin / "refs/heads/main").read_text(encoding="utf-8").strip())
        monkeypatch.setattr(fix_revert.sweep, "gh_for", lambda _dir: self.gh)
        monkeypatch.setattr(fix_revert.fix_trees.sweep, "gh_for", lambda _dir: self.gh)
        self.journal = fix_findings.Journal(self.root / "devkit")

    def write(self, path: str, text: str, subject: str, *message: str) -> str:
        (self.author / path).parent.mkdir(parents=True, exist_ok=True)
        (self.author / path).write_text(text, encoding="utf-8", newline="\n")
        _git(self.author, "add", ".")
        _git(self.author, "commit", "-m", subject, *message)
        return _git(self.author, "rev-parse", "HEAD")

    def tidy(self, path: str, text: str) -> str:
        (self.author / path).write_text(text, encoding="utf-8", newline="\n")
        _git(self.author, "add", ".")
        bot = f"user.name={fix_revert.TIDY_AUTHOR}"
        _git(self.author, "-c", bot, "commit", "-m", fix_revert.TIDY_SUBJECT)
        return _git(self.author, "rev-parse", "HEAD")

    def fail(
        self, sha: str, *jobs: str, conclusion: str = "failure", said: tuple[str, ...] = ()
    ) -> None:
        """The gate failed `sha` on `jobs`: this run is the newest. `said` is what each
        failed job's log names, as pytest's `FAILED <id>` lines."""
        run_id = str(len(self.runs) + 100)
        self.runs.insert(0, run(sha, conclusion, run_id=int(run_id)))
        self.jobs[run_id] = [job(name) for name in jobs or ("Tests",)]
        if said:
            for index, one in enumerate(self.jobs[run_id]):
                one["databaseId"] = f"{run_id}{index}"
                stamp = "2026-11-06T12:00:00.0000000Z"
                self.logs[one["databaseId"]] = "".join(
                    f"{stamp} FAILED {ident} - assert 0\n" for ident in said
                )

    def passes(self, sha: str, *jobs: str) -> None:
        """The gate passed `sha`, running `jobs` green: this run is the newest."""
        run_id = str(len(self.runs) + 100)
        self.runs.insert(0, run(sha, "success", run_id=int(run_id)))
        self.jobs[run_id] = [job(name, "success") for name in jobs or ("Tests", "Lint")]

    def gh(self, *args):
        if args[:2] == ("run", "list"):
            return subprocess.CompletedProcess(args, 0, json.dumps(self.runs), "")
        if args[:2] == ("run", "view"):
            if self.view_fails:
                return subprocess.CompletedProcess(args, 1, "", "HTTP 502")
            jobs = {"jobs": self.jobs[args[2]]}
            return subprocess.CompletedProcess(args, 0, json.dumps(jobs), "")
        if args[:1] == ("api",) and args[-1].endswith("/logs"):
            job_id = args[-1].split("/")[-2]
            return subprocess.CompletedProcess(args, 0, self.logs.get(job_id, ""), "")
        if args[:2] == ("pr", "list"):
            if self.gh_fails:
                return subprocess.CompletedProcess(args, 1, "", "HTTP 502")
            head = args[args.index("--head") + 1]
            return subprocess.CompletedProcess(args, 0, json.dumps(self.pulls.get(head, [])), "")
        raise AssertionError(f"unexpected gh {args}")

    def fetch(self) -> None:
        _git(self.checkout, "fetch", "--quiet", "origin")

    def ctx(self, mode: str = fix_cycle.DISPATCH, direct=("roguelike",), hours: float = 0.0):
        return fix_loop.Context(
            self.root,
            ["roguelike"],
            self.root / "devkit",
            self.root / "ledger",
            self.root / "history",
            mode,
            self.started + _dt.timedelta(hours=hours),
            None,
            frozenset(direct),
        )

    def failure(self, **fields) -> fix_plan.Failure:
        return red(sha=_git(self.author, "rev-parse", "HEAD"), **fields)

    def a_pass(self, hours: float = 0.0, mode=fix_cycle.DISPATCH, direct=("roguelike",)):
        self.fetch()
        ctx = self.ctx(mode, direct, hours)
        return fix_revert.tend(ctx, [self.failure()], self.journal)

    def tend(self, mode=fix_cycle.DISPATCH, direct=("roguelike",)) -> list[str]:
        """A pass that sees the red, then the one past its grace."""
        assert self.a_pass(direct=direct) == []
        return self.a_pass(3.0, mode, direct)

    def tree_of(self, branch: str) -> Path:
        listed = _git(self.checkout, "worktree", "list", "--porcelain")
        blocks = [block.splitlines() for block in listed.split("\n\n")]
        found = [
            b[0].removeprefix("worktree ") for b in blocks if f"branch refs/heads/{branch}" in b
        ]
        return Path(found[0])

    def no_tree_was_cut(self) -> bool:
        return _git(self.checkout, "worktree", "list").count("\n") == 0


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def test_a_range_past_its_grace_becomes_a_revert_left_for_the_ship_task(world):
    bad = world.write("a.txt", "two\n", "Break a thing (#1)")
    world.fail(bad)
    [line] = world.tend()
    branch = f"agent/revert-{bad[:7]}"
    assert branch in line and "FAILED" not in line
    tree = world.tree_of(branch)
    assert (tree / "a.txt").read_text(encoding="utf-8") == "one\n"
    assert (tree / ship_intent.fix_reports.ORIGIN_FILE).is_file()
    subject, _ = ship_intent.parse_intent(
        (tree / ship_intent.INTENT_FILE).read_text(encoding="utf-8")
    )
    assert subject == 'Revert "Break a thing (#1)"'
    task = tomllib.loads((tree / ".devkit-queue" / f"reland-{bad[:7]}.toml").read_text("utf-8"))
    assert task["when"] == "merged" and bad in task["agent"]
    assert _git(tree, "diff", "--cached", "--name-only") == "a.txt", "staged for the ship task"


def test_it_ships_as_a_merge_now_pr_the_pass_owns(world):
    """The tree is the road every other change takes: the label, and that the pass may
    close it, both come from the mark `revert_one` leaves."""
    bad = world.write("a.txt", "two\n", "Break a thing (#1)")
    world.fail(bad)
    world.tend()
    tree = world.tree_of(f"agent/revert-{bad[:7]}")
    one = ship_intent.Intent("roguelike", tree, f"agent/revert-{bad[:7]}", "S", "B", direct=True)
    assert ship_intent.labels_for(direct=True) == ("merge-now",)
    assert ship_intent.pass_owned(one)


def test_the_culprit_is_the_commit_after_a_release_not_the_release(world):
    """D1, as it happened: `[Release vX, Y]` with Y's run on the same job."""
    release = world.write("v.txt", "1\n", "Release v0.11.84 (#742)")
    culprit = world.write("a.txt", "two\n", "Break the suite (#743)")
    world.fail(release)
    world.fail(culprit)
    assert [line.split()[1] for line in world.tend()] == [culprit[:7]]


def test_a_run_that_was_refused_is_not_the_first_red(world):
    """D1: an outage on the older commit must not name it."""
    older = world.write("b.txt", "b\n", "Add b (#1)")
    bad = world.write("a.txt", "two\n", "Break a thing (#2)")
    world.fail(older, conclusion="startup_failure")
    world.fail(bad)
    lines = world.tend()
    assert [line.split()[1] for line in lines] == [bad[:7], older[:7]], "unjudged, so in range"
    assert world.tree_of(f"agent/revert-{older[:7]}")


def test_a_commit_that_failed_other_jobs_is_left_alone(world):
    lint = world.write("b.txt", "b\n", "Lint it red (#1)")
    bad = world.write("a.txt", "two\n", "Break a thing (#2)")
    world.fail(lint, "Lint")
    world.fail(bad, "Tests")
    assert [line.split()[1] for line in world.tend()] == [bad[:7]]


def test_a_later_commit_that_adds_a_failure_inside_a_red_job_is_reverted_too(world):
    """7af7392e: the job-level range named the first red commit only, and the revert
    left main red on what a later commit added; the job logs say which commit that was."""
    first = world.write("a.txt", "two\n", "Break x (#1)")
    between = world.write("b.txt", "b\n", "Add b (#2)")
    later = world.write("c.txt", "c\n", "Break y (#3)")
    world.fail(first, said=(X,))
    world.fail(between, said=(X,))
    world.fail(later, said=(X, Y))
    lines = world.tend()
    assert [line.split()[1] for line in lines] == [later[:7], between[:7], first[:7]]


def test_a_job_never_green_reverts_nothing(world):
    """5d5a12c1: agent-terminal's E2E job was red on every run from the one that added it,
    and the pass reverted two commits that could not have caused it."""
    bad = world.write("a.txt", "two\n", "Add a thing (#1)")
    world.fail(bad, "E2E")
    assert world.tend() == [] and world.no_tree_was_cut()


def test_a_job_green_once_and_never_green_beside_it_reverts_for_the_green_one(world):
    bad = world.write("a.txt", "two\n", "Break a thing (#1)")
    world.fail(bad, "E2E", "Tests")
    assert [line.split()[1] for line in world.tend()] == [bad[:7]]


def test_a_passed_run_whose_jobs_cannot_be_read_reverts_nothing(world, monkeypatch):
    bad = world.write("a.txt", "two\n", "Break a thing (#1)")
    world.fail(bad)
    green_run = str(world.runs[-1]["databaseId"])

    def gh(*args):
        if args[:3] == ("run", "view", green_run):
            return subprocess.CompletedProcess(args, 1, "", "HTTP 502")
        return world.gh(*args)

    monkeypatch.setattr(fix_revert.sweep, "gh_for", lambda _dir: gh)
    assert world.tend() == [] and world.no_tree_was_cut()


def test_a_commit_of_task_files_alone_is_never_reverted(world):
    """5d5a12c1 / 02e32438: reverting f5e0fac's task-file cleanup put a finished task back."""
    queue = world.write(".devkit-queue/reland-abc1234.toml", 'run = "x"\n', "Queue it (#1)")
    bad = world.write("a.txt", "two\n", "Break a thing (#2)")
    world.fail(bad)
    assert [line.split()[1] for line in world.tend()] == [bad[:7]]
    assert queue[:7] not in _git(world.checkout, "branch", "--list", "agent/revert-*")


def test_a_reverted_commit_carries_what_was_red_before_it(world):
    first = world.write("a.txt", "two\n", "Break x (#1)")
    later = world.write("c.txt", "c\n", "Break y (#2)")
    world.fail(first, said=(X,))
    world.fail(later, said=(X, Y))
    world.fetch()
    found = fix_revert.read_range(world.checkout, world.failure(signature=(X, Y)))
    assert [(c.sha, c.red_before) for c in found] == [(first, frozenset()), (later, {X})]


def test_nothing_is_reverted_when_nothing_matches_the_tips_jobs(world):
    """The tip's own run did not conclude `failure`: it is the fixer's."""
    bad = world.write("a.txt", "two\n", "Break a thing (#1)")
    world.fail(bad, conclusion="timed_out")
    assert world.tend() == [] and world.no_tree_was_cut()


def test_a_job_read_that_fails_reverts_nothing_rather_than_guess(world):
    bad = world.write("a.txt", "two\n", "Break a thing (#1)")
    world.fail(bad)
    world.view_fails = True
    assert world.tend() == [] and world.no_tree_was_cut()


def test_each_commit_of_the_range_is_reverted_newest_first_and_tidy_is_not(world):
    one = world.write("b.txt", "b\n", "Add b (#1)")
    world.tidy("a.txt", "one\n\n")
    two = world.write("c.txt", "c\n", "Add c (#2)")
    world.fail(two)
    lines = world.tend()
    assert [line.split()[1] for line in lines] == [two[:7], one[:7]]
    assert not [line for line in lines if "Tidy" in line]


def test_a_tidy_commit_over_the_target_is_reverted_with_it(world):
    """D2: tidy reformats the lines of the commit it follows, so `git revert X` alone
    conflicts in the normal case. The tree must also commit: the ship task does."""
    bad = world.write("code.py", "x=1\ny=2\n", "Break a thing (#1)")
    tidy = world.tidy("code.py", "x = 1\ny = 2\n")
    other = world.write("b.txt", "b\n", "Add b (#2)")
    world.fail(other)
    world.fail(bad)
    [line] = world.tend()
    assert "FAILED" not in line and "conflicts" not in line
    tree = world.tree_of(f"agent/revert-{bad[:7]}")
    assert not (tree / "code.py").exists() and (tree / "b.txt").is_file()
    intent = (tree / ship_intent.INTENT_FILE).read_text(encoding="utf-8")
    assert f"`{tidy[:7]}`" in intent and "the next tidy formats again" in intent
    _git(tree, "add", "-A")
    _git(tree, "commit", "-m", "the ship task's commit")
    assert "code.py" not in _git(tree, "ls-files")


def test_a_tidy_commit_over_the_target_conflicts_without_being_reverted(world):
    """That D2 is real: the same history, with the tidy step taken away."""
    bad = world.write("code.py", "x=1\ny=2\n", "Break a thing (#1)")
    world.tidy("code.py", "x = 1\ny = 2\n")
    world.fetch()
    tree = world.tmp / "plain"
    _git(world.checkout, "worktree", "add", "--detach", str(tree), "origin/main")
    plain = subprocess.run(
        ["git", "revert", "--no-commit", bad], cwd=tree, capture_output=True, text=True, check=False
    )
    assert plain.returncode != 0


def test_a_tidy_commit_over_other_files_stays(world):
    bad = world.write("code.py", "x=1\n", "Break a thing (#1)")
    world.tidy("a.txt", "one\n\n")
    tip = world.write("b.txt", "b\n", "Add b (#2)")
    world.fail(tip)
    world.fail(bad)
    world.tend()
    tree = world.tree_of(f"agent/revert-{bad[:7]}")
    assert (tree / "a.txt").read_text(encoding="utf-8") == "one\n\n"


def test_a_session_commit_with_a_tidy_subject_is_reverted(world):
    """D4."""
    bad = world.write("a.txt", "two\n", "Tidy: drop the helper (#1)")
    world.fail(bad)
    assert [line.split()[1] for line in world.tend()] == [bad[:7]]


def test_a_first_pass_after_a_sleep_gives_the_fixer_its_chance(world):
    """D3: measured from the commit, the first pass after the PC woke sent a fixer and the
    revert together. Here the commit is five hours old when a pass first sees it."""
    bad = world.write("a.txt", "two\n", "Break a thing (#1)")
    world.fail(bad)
    assert world.a_pass(5.0) == []
    assert world.a_pass(5.25) == [], "the grace runs from that first pass"
    assert world.a_pass(5.5) != []


def test_a_fixer_still_at_the_red_holds_the_revert_until_the_ceiling(world):
    """Reverting under a fixer about to land queues the same work twice. It holds out
    loud, and only to the ceiling: a fixer that has not landed by then is not landing."""
    bad = world.write("a.txt", "two\n", "Break a thing (#1)")
    world.fail(bad)
    assert world.a_pass() == []
    sent = (world.started + _dt.timedelta(minutes=2)).isoformat(timespec="seconds")
    key = f"{fix_plan.BRANCH}:roguelike:0:{bad}:0123456789ab:{fix_plan.DISPATCH}"
    world.root.mkdir(parents=True, exist_ok=True)
    (world.root / "ledger").write_text(json.dumps({key: {"when": sent, "sent": 1}}), "utf-8")
    [held] = world.a_pass(0.5)
    assert "holds the revert" in held and sent in held and world.no_tree_was_cut()
    assert "FAILED" not in held, "a hold is not filed"
    [line] = world.a_pass(0.75)
    assert f"agent/revert-{bad[:7]}" in line


def test_unreadable_state_starts_the_grace_again(world):
    bad = world.write("a.txt", "two\n", "Break a thing (#1)")
    world.fail(bad)
    assert world.a_pass() == []
    state = world.root / "devkit" / red_seen.STATE_DIR / "roguelike.json"
    state.write_text("not json", encoding="utf-8")
    assert world.a_pass(3.0) == []
    assert world.a_pass(5.0) != []


def test_a_new_culprit_starts_its_own_grace(world):
    bad = world.write("a.txt", "two\n", "Break a thing (#1)")
    world.fail(bad)
    assert world.a_pass() == []
    world.passes(bad)
    other = world.write("b.txt", "b\n", "Break another (#2)")
    world.fail(other)
    assert world.a_pass(3.0) == []
    assert world.a_pass(5.0) != []


def test_a_re_land_that_goes_red_is_reverted_once_more_and_queues_nothing(world):
    """D4: the cycle ends at one, with the devkit session told."""
    original = "a" * 40
    bad = world.write("a.txt", "two\n", "Land it again (#3)", "-m", f"Reland-of: {original}")
    world.fail(bad)
    [line] = world.tend()
    assert "FAILED" not in line
    tree = world.tree_of(f"agent/revert-{bad[:7]}")
    assert not (tree / ".devkit-queue").exists()
    assert (tree / "a.txt").read_text(encoding="utf-8") == "one\n"
    assert [f.kind for f in world.journal.findings] == ["reland-red-again"]
    assert original in Path(world.journal.findings[0].evidence).read_text(encoding="utf-8")


def test_a_gated_project_is_never_reverted(world):
    bad = world.write("a.txt", "two\n", "Break a thing (#1)")
    world.fail(bad)
    assert world.tend(direct=()) == [] and world.no_tree_was_cut()


def test_a_project_with_no_green_yet_has_no_range(world):
    bad = world.write("a.txt", "two\n", "Break a thing (#1)")
    world.fail(bad)
    _git(world.author, "push", "origin", "--delete", "green")
    _git(world.checkout, "fetch", "--quiet", "--prune", "origin")
    assert world.tend() == []


def test_a_plan_says_what_it_would_revert_and_cuts_nothing(world):
    bad = world.write("a.txt", "two\n", "Break a thing (#1)")
    world.fail(bad)
    assert world.tend(mode=fix_cycle.PLAN) == [
        f"roguelike {bad[:7]} -- would revert: Break a thing (#1)"
    ]
    assert world.no_tree_was_cut()


def test_a_plan_starts_no_clock(world):
    bad = world.write("a.txt", "two\n", "Break a thing (#1)")
    world.fail(bad)
    assert world.a_pass(mode=fix_cycle.PLAN) == []
    assert not (world.root / "devkit" / red_seen.STATE_DIR).exists()


def test_one_revert_per_sha_while_its_intent_waits_for_the_ship_task(world):
    bad = world.write("a.txt", "two\n", "Break a thing (#1)")
    world.fail(bad)
    assert world.tend()
    assert world.a_pass(4.0) == [], "the branch is here, if not on origin yet"


def test_one_revert_per_sha_when_the_branch_is_on_origin(world):
    bad = world.write("a.txt", "two\n", "Break a thing (#1)")
    world.fail(bad)
    _git(world.author, "push", "origin", f"HEAD:refs/heads/agent/revert-{bad[:7]}")
    assert world.tend() == []


def test_one_revert_per_sha_after_its_merged_branch_was_deleted(world):
    """Judged by the branch alone this would revert again on every pass while the branch
    stayed red: merging deletes it, and a PR that ever headed it is what remains."""
    bad = world.write("a.txt", "two\n", "Break a thing (#1)")
    world.fail(bad)
    world.pulls[f"agent/revert-{bad[:7]}"] = [{"number": 9}]
    assert world.tend() == []


def test_one_revert_per_sha_when_another_pc_claimed_it_first(world):
    """Two PCs at one red each cut a tree before either pushed: tvshell's 419e85f was
    reverted twice within a second, and the twin's push failed every pass (3942938c)."""
    bad = world.write("a.txt", "two\n", "Break a thing (#1)")
    world.fail(bad)
    git = fix_revert.sweep.git_for(world.checkout)
    other = fix_revert.job_claims.claim(git, f"revert-{bad[:12]}", "revert", "other-pc")
    assert other.won
    [line] = world.tend()
    assert "claimed by other-pc" in line and "FAILED" not in line
    assert world.no_tree_was_cut()


def test_the_revert_claim_is_taken_on_origin_and_held_against_another_pc(world):
    bad = world.write("a.txt", "two\n", "Break a thing (#1)")
    world.fail(bad)
    [line] = world.tend()
    assert f"agent/revert-{bad[:7]}" in line
    git = fix_revert.sweep.git_for(world.checkout)
    late = fix_revert.job_claims.claim(git, f"revert-{bad[:12]}", "revert", "other-pc")
    assert late.outcome == fix_revert.job_claims.LOST


def test_revert_claim_is_held_again_by_its_own_host_and_refused_to_another(world, monkeypatch):
    bad = world.write("a.txt", "two\n", "Break a thing (#1)")
    commit = fix_revert.Commit(bad, "Break a thing (#1)", 0.0)
    assert fix_revert.revert_claim(world.checkout, commit) == ""
    assert fix_revert.revert_claim(world.checkout, commit) == "", "a holder gets it back"
    monkeypatch.setattr(fix_revert.fix_findings.harness_events, "host_name", lambda: "other")
    assert "claimed by" in fix_revert.revert_claim(world.checkout, commit)


def test_a_claim_that_cannot_be_made_reverts_nothing(world, monkeypatch):
    bad = world.write("a.txt", "two\n", "Break a thing (#1)")
    world.fail(bad)
    failed = fix_revert.job_claims.Attempt(fix_revert.job_claims.FAILED, said="no network")
    monkeypatch.setattr(fix_revert.job_claims, "claim", lambda *_a, **_k: failed)
    [line] = world.tend()
    assert "could not claim" in line and "no network" in line and "FAILED" not in line
    assert world.no_tree_was_cut()


def test_a_plan_takes_no_revert_claim(world, monkeypatch):
    bad = world.write("a.txt", "two\n", "Break a thing (#1)")
    world.fail(bad)

    def refuse(*_a, **_k):
        raise AssertionError("a plan claimed")

    monkeypatch.setattr(fix_revert.job_claims, "claim", refuse)
    assert world.tend(mode=fix_cycle.PLAN)


def test_a_gh_that_cannot_say_reverts_nothing(world):
    bad = world.write("a.txt", "two\n", "Break a thing (#1)")
    world.fail(bad)
    world.gh_fails = True
    assert world.tend() == []


def test_a_revert_that_conflicts_is_aborted_left_to_the_fixer_and_tried_again_later(world):
    """Not filed: the red's fixer owns it, and a finding re-filed after every resolve
    while the conflict lasts sent the devkit session at agent-terminal's red (9f56667d)."""
    bad = world.write("a.txt", "two\n", "Break a thing (#1)")
    tip = world.write("a.txt", "three\n", "Build on the thing (#2)")
    world.fail(bad)
    world.fail(tip)
    [line] = world.tend()
    assert "aborted, left to its fixer" in line and "FAILED" not in line
    assert " in a.txt" in line, "the record names what conflicted"
    assert world.journal.findings == []
    assert world.no_tree_was_cut(), "the tree went"
    branch = f"agent/revert-{bad[:7]}"
    assert _git(world.checkout, "branch", "--list", branch) == ""
    assert "left to its fixer" in world.a_pass(4.0)[0], "no branch, so the next pass may try"
    assert world.journal.findings == []


def test_conflicted_names_each_path_git_could_not_apply_once():
    said = (
        "Auto-merging pkg/a.py\n"
        "CONFLICT (content): Merge conflict in pkg/a.py\n"
        "CONFLICT (modify/delete): b.txt deleted in HEAD and modified in parent of x. "
        "Version parent of x of b.txt left in tree.\n"
        "CONFLICT (content): Merge conflict in c.txt\n"
        "CONFLICT (content): Merge conflict in pkg/a.py\n"
    )
    assert fix_revert.conflicted(said) == " in pkg/a.py, c.txt"
    assert fix_revert.conflicted("error: could not revert abc\n") == ""


def test_a_commit_already_undone_on_the_branch_leaves_nothing_behind(world):
    bad = world.write("a.txt", "two\n", "Break a thing (#1)")
    undone = world.write("a.txt", "one\n", "Undo it by hand (#2)")
    world.fail(bad)
    world.fail(undone)
    [line] = world.tend()
    assert "already undone" in line and world.no_tree_was_cut()


def test_a_range_too_long_to_trust_is_filed_and_none_reverted(world, monkeypatch):
    """A stuck `green` makes every commit since look like the cause."""
    monkeypatch.setattr(fix_revert, "MOST_REVERTS", 2)
    world.write("b.txt", "b\n", "Add b (#1)")
    world.write("c.txt", "c\n", "Add c (#2)")
    bad = world.write("d.txt", "d\n", "Add d (#3)")
    world.fail(bad)
    [line] = world.tend()
    assert "none reverted" in line
    assert [f.kind for f in world.journal.findings] == ["revert-range-long"]
    assert world.no_tree_was_cut()


def test_a_merge_commit_is_reverted_against_its_first_parent(world):
    _git(world.author, "switch", "-c", "feature")
    world_file = world.author / "feature.txt"
    world_file.write_text("f\n", encoding="utf-8", newline="\n")
    _git(world.author, "add", ".")
    _git(world.author, "commit", "-m", "work")
    _git(world.author, "switch", "main")
    _git(world.author, "merge", "--no-ff", "-m", "Merge pull request #4", "feature")
    _git(world.author, "push", "origin", "main")
    bad = _git(world.author, "rev-parse", "HEAD")
    world.fail(bad)
    [line] = world.tend()
    assert "FAILED" not in line
    assert not (world.tree_of(f"agent/revert-{bad[:7]}") / "feature.txt").exists()


def test_the_steps_of_one_revert_each_read_on_their_own(world):
    bad = world.write("a.txt", "two\n", "Break a thing (#1)")
    world.fail(bad)
    world.fetch()
    failure = world.failure()
    [one] = fix_revert.read_range(world.checkout, failure)
    assert one.sha == bad and not fix_revert.reverted_before(world.checkout, one)
    assert fix_revert.touched(world.checkout, one) == {"a.txt"}
    assert fix_revert.tidied_after(world.checkout, one, "main") == ()
    line = fix_revert.revert_one("roguelike", world.checkout, one, failure, world.journal)
    assert one.branch in line and fix_revert.reverted_before(world.checkout, one)
    tree = world.tree_of(one.branch)
    assert fix_revert.discard(world.checkout, tree, one.branch) == ""
    assert not tree.exists() and not fix_revert.reverted_before(world.checkout, one)
    assert fix_revert.revert_range(world.ctx(), failure, world.journal) == []
    lines = fix_revert.revert_range(world.ctx(hours=3.0), failure, world.journal)
    assert [text.split()[1] for text in lines] == [one.short]


def test_a_tree_git_will_not_remove_is_said_in_a_line_the_pass_files(world, tmp_path):
    left = fix_revert.discard(world.checkout, tmp_path / "not-a-worktree", "agent/nowhere")
    assert "FAILED to discard" in left


def test_red_on_a_gate_that_implicates_nothing_cuts_nothing(world):
    bad = world.write("a.txt", "two\n", "Break a thing (#1)")
    world.fail(bad)
    world.fetch()
    lost = world.failure(signature=(f"Tests {fix_plan.UNSTARTED}",))
    assert fix_revert.tend(world.ctx(hours=3.0), [lost], world.journal) == []


def test_green_sha_is_where_green_stands(world):
    world.fetch()
    assert fix_revert.green_sha(world.checkout) == _git(world.checkout, "rev-parse", "origin/green")


# --- the tidy grace -----------------------------------------------------------------


FORMAT = ("Lint + hook-script tests / Format",)


def test_a_tidy_red_is_marked_once_its_grace_is_up_and_not_before(world):
    """D5: a skip that held forever gave a permanent red no fixer."""
    world.fetch()
    failure = world.failure(signature=FORMAT)
    assert fix_revert.mark_tidy_lapsed(world.ctx(), [failure]) == [failure]
    assert fix_revert.mark_tidy_lapsed(world.ctx(hours=0.5), [failure]) == [failure]
    [marked] = fix_revert.mark_tidy_lapsed(world.ctx(hours=1.0), [failure])
    assert marked.tidy_lapsed


def test_a_tidy_red_on_a_gated_project_or_any_other_red_is_not_marked(world):
    world.fetch()
    formatting = world.failure(signature=FORMAT)
    assert fix_revert.mark_tidy_lapsed(world.ctx(direct=(), hours=2.0), [formatting]) == [
        formatting
    ]
    other = world.failure()
    assert fix_revert.mark_tidy_lapsed(world.ctx(hours=2.0), [other]) == [other]


def test_green_moving_on_starts_the_tidy_clock_again(world):
    """The same formatting red next week is not this one."""
    world.fetch()
    failure = world.failure(signature=FORMAT)
    fix_revert.mark_tidy_lapsed(world.ctx(), [failure])
    moved = world.write("b.txt", "b\n", "Add b (#1)")
    _git(world.author, "push", "origin", f"{moved}:refs/heads/green")
    world.fetch()
    assert fix_revert.mark_tidy_lapsed(world.ctx(hours=2.0), [failure]) == [failure]


def test_a_plan_marks_nothing_and_writes_nothing(world):
    world.fetch()
    failure = world.failure(signature=FORMAT)
    assert fix_revert.mark_tidy_lapsed(world.ctx(fix_cycle.PLAN, hours=2.0), [failure]) == [failure]
    assert not (world.root / "devkit" / red_seen.STATE_DIR).exists()
