"""Tests for scripts/release-pipeline.py (cutting a release as one click).

The suite is weighted towards `gate_verdict`, because that is the step the pipeline
exists to encode. Every other step is a command a human could type correctly; that one
is a judgement -- *this* red, and only this red, is the release's own chicken-and-egg --
and the cost of getting it wrong is a broken release tagged and adopted by five
consumers before anyone looks.

The plumbing that talks to `gh` is deliberately thin and is exercised through its pure
seams (`gate_state` over a rollup payload, `failing_test_names` over an artifact) rather
than by mocking a subprocess tree, which would pin `gh`'s flag spellings and nothing
else.
"""

import datetime as _dt
import inspect
import json
import os
import subprocess
from pathlib import Path

import pytest

from support import REPO_ROOT, load_script

rp = load_script("scripts/release-pipeline.py")
rel = load_script("scripts/release.py")
up = load_script("scripts/upgrade-project.py")
devkit_project = load_script("scripts/devkit_project.py")
worktree_env = load_script("scripts/worktree_env.py")

TAGS = ["v0.1.0", "v0.9.0", "v0.10.0", "v0.11.1"]


# --- picking the version ------------------------------------------------------


def test_the_newest_release_is_the_highest_not_the_last_alphabetically():
    """`v0.9.0` sorts after `v0.11.1` as a string, and a pipeline that believes that
    cuts v0.9.1 over the top of eleven releases -- moving nothing, but pinning every
    project generated afterwards to a version behind the one it shipped with."""
    assert rp.newest_release(TAGS) == "v0.11.1"
    assert rp.newest_release(["v0.9.0", "v0.10.0"]) == "v0.10.0"


def test_a_bump_level_moves_the_newest_release():
    assert rp.next_version(TAGS, "patch") == ("v0.11.2", "")
    assert rp.next_version(TAGS, "minor") == ("v0.12.0", "")
    assert rp.next_version(TAGS, "major") == ("v1.0.0", "")


def test_a_minor_or_major_bump_resets_what_it_supersedes():
    """v0.11.1 -> v0.12.0, never v0.12.1: the patch component is a count within a minor
    line, so carrying it forward invents a release that was never cut."""
    assert rp.next_version(["v3.4.7"], "minor") == ("v3.5.0", "")
    assert rp.next_version(["v3.4.7"], "major") == ("v4.0.0", "")


def test_an_explicit_version_is_accepted_and_still_checked_for_reuse():
    assert rp.next_version(TAGS, "v2.0.0") == ("v2.0.0", "")
    version, refusal = rp.next_version(TAGS, "v0.9.0")
    assert version == "" and "immutable" in refusal


def test_a_level_that_is_neither_a_bump_nor_a_tag_is_refused():
    version, refusal = rp.next_version(TAGS, "0.11.2")
    assert version == ""
    assert "vMAJOR.MINOR.PATCH" in refusal


def test_a_repo_with_no_tags_still_resolves_to_a_first_release():
    """ "No tags" is the state this script exists to end, so it may not be the state that
    makes it crash."""
    assert rp.next_version([], "patch") == (rp.FIRST_VERSION, "")


def test_unparseable_tags_are_ignored_rather_than_ranked():
    """A repo carries tags that are not releases -- `nightly`, `v2-old`, a vendor pin."""
    assert rp.newest_release(["nightly", "v0.2.0", "v2-old"]) == "v0.2.0"
    assert rp.newest_release(["nightly"]) == ""


# --- reading the gate ---------------------------------------------------------


def check(name, conclusion="SUCCESS", status="COMPLETED"):
    return {"name": name, "status": status, "conclusion": conclusion, "detailsUrl": ""}


def test_an_empty_rollup_is_unknown_not_green():
    """A PR opened by a token gets no gate at all, and "no checks" read as "all passed"
    is how that failure merges itself."""
    assert rp.gate_state([]).state == "NONE"
    verdict, reason = rp.gate_verdict(rp.Gate("NONE"), [])
    assert verdict == rp.VERDICT_STOP
    assert "gh auth status" in reason


def test_a_running_check_holds_the_whole_gate_pending():
    gate = rp.gate_state([check("A"), check("B", conclusion="", status="IN_PROGRESS")])
    assert gate.state == "PENDING" and gate.pending == ("B",)
    assert rp.gate_verdict(gate, [])[0] == rp.VERDICT_WAIT


def test_a_check_with_a_conclusion_is_finished_whatever_its_status_says():
    """d8f332ca: GitHub left a passed job `IN_PROGRESS` for good."""
    assert rp.gate_state([check("A", status="IN_PROGRESS")]).state == "PASSED"
    stuck = check("A", conclusion="FAILURE", status="IN_PROGRESS")
    assert rp.gate_state([stuck]).failed == ("A",)


def test_a_skipped_or_neutral_check_is_not_a_failure():
    gate = rp.gate_state([check("A", "SKIPPED"), check("B", "NEUTRAL")])
    assert gate.state == "PASSED"


def test_a_legacy_commit_status_is_read_from_state():
    """`statusCheckRollup` mixes CheckRun entries with legacy StatusContext ones, which
    carry `context`/`state` instead of `name`/`conclusion`."""
    gate = rp.gate_state([{"context": "legacy", "state": "FAILURE"}])
    assert gate.state == "FAILED" and gate.failed == ("legacy",)


def test_the_expected_red_is_the_only_red_that_may_be_merged():
    gate = rp.Gate("FAILED", failed=(rp.GATE_TEST_JOB,))
    verdict, reason = rp.gate_verdict(gate, [rp.EXPECTED_RED_TEST])
    assert verdict == rp.VERDICT_PROCEED
    assert rp.EXPECTED_RED_TEST in reason


def test_a_second_failing_test_in_the_same_job_stops_the_release():
    """The failure this encodes: the expected red is present, so a human scanning the
    job name sees what they expected and merges. The second name is the broken release."""
    gate = rp.Gate("FAILED", failed=(rp.GATE_TEST_JOB,))
    verdict, reason = rp.gate_verdict(gate, [rp.EXPECTED_RED_TEST, "test_manifest_is_complete"])
    assert verdict == rp.VERDICT_STOP
    assert "test_manifest_is_complete" in reason


def test_a_failure_in_another_job_stops_the_release():
    gate = rp.Gate("FAILED", failed=("Pre-commit gate (the channel devkit publishes)",))
    verdict, reason = rp.gate_verdict(gate, [rp.EXPECTED_RED_TEST])
    assert verdict == rp.VERDICT_STOP
    assert "Pre-commit" in reason


def test_a_test_job_that_named_no_tests_stops_the_release():
    """The test job fails before the suite too -- markdown, format, lint, mypy, and the
    vendored hook tests all run first. An unreadable or absent artifact is therefore
    "nobody could look", which is the same evidence as "nothing failed" and must not be
    read as the safe one."""
    verdict, reason = rp.gate_verdict(rp.Gate("FAILED", failed=(rp.GATE_TEST_JOB,)), [])
    assert verdict == rp.VERDICT_STOP
    assert "lint" in reason


def test_a_fully_green_gate_proceeds():
    """Not the documented case -- it means CI resolved no tag to compare against, so the
    check skipped -- but green is no reason to strand a release."""
    verdict, _ = rp.gate_verdict(rp.Gate("PASSED"), [])
    assert verdict == rp.VERDICT_PROCEED


# --- waiting for the gate to settle -------------------------------------------


def watcher(monkeypatch, watch_results, rollups):
    """Drive `wait_for_checks` over scripted `gh` outcomes; returns the calls made."""
    calls: list[list[str]] = []
    results = iter(watch_results)
    payloads = iter(rollups)

    def run(cmd, cwd=None, capture=True):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, next(results))

    monkeypatch.setattr(rp, "_run", run)
    monkeypatch.setattr(rp, "pr_rollup", lambda _devkit, _number: next(payloads))
    monkeypatch.setattr(rp.time, "sleep", lambda _seconds: None)
    return calls


def test_a_rollup_that_is_still_running_does_not_end_the_wait(tmp_path, monkeypatch):
    """The failure this encodes stranded the v0.11.8 release. `--watch` lost the enqueue
    race and exited 1 with "no checks reported"; by the time the retry read the rollup
    the gate had appeared, so a non-empty rollup ended the wait while both jobs were
    still running -- and `gate_verdict` turned that PENDING gate into a STOP."""
    calls = watcher(
        monkeypatch,
        watch_results=[1, 1],
        rollups=[
            [check("A", conclusion="", status="IN_PROGRESS")],
            [check(rp.GATE_TEST_JOB, conclusion="FAILURE")],
        ],
    )

    rp.wait_for_checks(tmp_path, 256)

    assert len(calls) == 2
    watch = ["gh", "pr", "checks", "256", "--watch", "--interval", "30"]
    assert all(call == watch for call in calls)


def test_a_settled_rollup_ends_the_wait(tmp_path, monkeypatch):
    """The other half: `--watch` exits 1 for a red gate too, and once nothing is running
    that red *is* the answer. Re-watching it would cost another blocking call and change
    no verdict."""
    calls = watcher(
        monkeypatch,
        watch_results=[1],
        rollups=[[check(rp.GATE_TEST_JOB, conclusion="FAILURE")]],
    )

    rp.wait_for_checks(tmp_path, 256)

    assert len(calls) == 1


def test_an_empty_rollup_keeps_waiting(tmp_path, monkeypatch):
    """ "No checks reported" with nothing in the rollup is the race itself -- the case
    the retry loop was written for, which the settled check must not regress."""
    calls = watcher(
        monkeypatch,
        watch_results=[1, 0],
        rollups=[[]],
    )

    rp.wait_for_checks(tmp_path, 256)

    assert len(calls) == 2


def test_gate_progress_keeps_the_four_answers_the_wait_turns_on_apart():
    """Nothing reported yet, a read gh could not make, reported but still running, and
    reported and done -- of which only the last ends the wait."""
    assert rp.gate_progress([]) == rp.ABSENT
    assert rp.gate_progress(None) == rp.UNREADABLE
    assert rp.gate_progress([check("A", conclusion="", status="QUEUED")]) == rp.RUNNING
    assert rp.gate_progress([check(rp.GATE_TEST_JOB, conclusion="FAILURE")]) == rp.SETTLED


def test_a_refused_watch_on_a_running_gate_outlasts_the_no_checks_window(tmp_path, monkeypatch):
    """4965658f: GitHub's rate limit refused `--watch` at once, the 180 s meant for "no
    checks yet" went on refusals, and #1114 was judged while its gate still ran. Past
    that window, an unreadable or running gate is still waited on."""
    past = rp.CHECKS_APPEAR_TIMEOUT + 1.0
    clock = iter([0.0, past, past * 2])
    monkeypatch.setattr(rp.time, "monotonic", lambda: next(clock))
    sleeps: list[float] = []
    running = [check("A", conclusion="", status="IN_PROGRESS")]
    calls = watcher(
        monkeypatch,
        watch_results=[1, 1, 1],
        rollups=[None, running, [check(rp.GATE_TEST_JOB, conclusion="FAILURE")]],
    )
    monkeypatch.setattr(rp.time, "sleep", sleeps.append)

    rp.wait_for_checks(tmp_path, 1114)

    assert len(calls) == 3
    # A running gate whose `--watch` exited was refused too: neither retry is the race's.
    assert sleeps == [rp.GH_REFUSED_INTERVAL, rp.GH_REFUSED_INTERVAL]


@pytest.mark.parametrize("rollup", [None, [check("A", conclusion="", status="IN_PROGRESS")]])
def test_a_gate_that_never_settles_gives_up_at_the_refusal_deadline(tmp_path, monkeypatch, rollup):
    clock = iter([0.0, rp.GH_REFUSED_TIMEOUT + 1.0])
    monkeypatch.setattr(rp.time, "monotonic", lambda: next(clock))
    calls = watcher(monkeypatch, watch_results=[1], rollups=[rollup])

    rp.wait_for_checks(tmp_path, 1114)

    assert len(calls) == 1


def test_the_refusal_deadline_stays_inside_the_release_claim():
    """A wait that outlasts `job_claims.RELEASE`'s TTL lets a second PC break the claim
    and cut the same release while this run still holds it."""
    ttl = rp.job_claims.TTL[rp.job_claims.RELEASE].total_seconds()
    assert rp.GH_REFUSED_TIMEOUT < ttl / 2


def test_rate_limited_reads_githubs_refusal_and_nothing_else():
    assert rp.rate_limited(RATE_LIMITED)
    assert rp.rate_limited("API RATE LIMIT exceeded")
    assert not rp.rate_limited("Pull request is not mergeable")
    assert not rp.rate_limited("")


RATE_LIMITED = "GraphQL: API rate limit already exceeded for user ID 5193653."


def gh_answers(monkeypatch, answers):
    """Script `_run`'s `gh pr view` answers as `(returncode, stdout, stderr)` triples."""
    replies = iter(answers)

    def run(cmd, cwd=None, capture=True):
        code, out, err = next(replies)
        return subprocess.CompletedProcess(cmd, code, out, err)

    monkeypatch.setattr(rp, "_run", run)


def test_a_rollup_gh_cannot_read_is_not_an_empty_one(tmp_path, monkeypatch):
    """#1114: a rate-limited read became [], which `gate_state` calls NONE, and the
    release stopped blaming a token for a gate that had run. The read now says so."""
    gh_answers(monkeypatch, [(1, "", RATE_LIMITED + "\n")])
    assert rp.read_rollup(tmp_path, 1114) == (None, RATE_LIMITED)

    gh_answers(monkeypatch, [(0, "not json", "")])
    assert rp.read_rollup(tmp_path, 1114)[0] is None

    gh_answers(monkeypatch, [(0, json.dumps({"statusCheckRollup": []}), "")])
    assert rp.read_rollup(tmp_path, 1114) == ([], "")

    payload = {"statusCheckRollup": [check("A"), "junk"]}
    gh_answers(monkeypatch, [(0, json.dumps(payload), "")])
    assert rp.read_rollup(tmp_path, 1114) == ([check("A")], "")


def test_an_unreadable_rollup_is_retried_until_it_answers(tmp_path, monkeypatch):
    gh_answers(
        monkeypatch,
        [(1, "", RATE_LIMITED), (0, json.dumps({"statusCheckRollup": [check("A")]}), "")],
    )
    monkeypatch.setattr(rp.time, "sleep", lambda _seconds: None)
    assert rp.settled_rollup(tmp_path, 1114) == ([check("A")], "")


def test_an_unreadable_rollup_gives_up_at_the_deadline_with_ghs_words(tmp_path, monkeypatch):
    gh_answers(monkeypatch, [(1, "", RATE_LIMITED)] * 3)
    monkeypatch.setattr(rp.time, "sleep", lambda _seconds: None)
    clock = iter([0.0, 1.0, rp.GH_REFUSED_TIMEOUT + 1])
    monkeypatch.setattr(rp.time, "monotonic", lambda: next(clock))
    assert rp.settled_rollup(tmp_path, 1114) == (None, RATE_LIMITED)


def test_a_rate_limited_read_is_retried_past_the_short_read_window(tmp_path, monkeypatch):
    """Five minutes is for a network blip; GitHub's rate limit outlasts it."""
    answered = (0, json.dumps({"statusCheckRollup": [check("A")]}), "")
    gh_answers(monkeypatch, [(1, "", RATE_LIMITED), answered])
    monkeypatch.setattr(rp.time, "sleep", lambda _seconds: None)
    clock = iter([0.0, rp.ROLLUP_READ_TIMEOUT + 1, rp.ROLLUP_READ_TIMEOUT + 2])
    monkeypatch.setattr(rp.time, "monotonic", lambda: next(clock))
    assert rp.settled_rollup(tmp_path, 1114) == ([check("A")], "")


def test_any_other_unreadable_rollup_gives_up_at_the_short_window(tmp_path, monkeypatch):
    gh_answers(monkeypatch, [(1, "", "connection reset")])
    monkeypatch.setattr(rp.time, "sleep", lambda _seconds: None)
    clock = iter([0.0, rp.ROLLUP_READ_TIMEOUT + 1])
    monkeypatch.setattr(rp.time, "monotonic", lambda: next(clock))
    assert rp.settled_rollup(tmp_path, 1114) == (None, "connection reset")


def merger(monkeypatch, outcomes):
    """Script `merge_release_pr`'s calls as `(merge stderr, state after)` pairs."""
    replies = iter(outcomes)
    current: dict[str, str] = {}
    merges: list[list[str]] = []

    def run(cmd, cwd=None, capture=True):
        if "DELETE" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        merges.append(list(cmd))
        current["err"], current["state"] = next(replies)
        return subprocess.CompletedProcess(cmd, 1 if current["err"] else 0, "", current["err"])

    def gh_json(args, _cwd):
        assert args[0] == "api", "the PR's state is read on REST, not GraphQL"
        return {"state": "closed", "merged": current["state"] == "MERGED"}

    monkeypatch.setattr(rp, "_run", run)
    monkeypatch.setattr(rp, "_gh_json", gh_json)
    monkeypatch.setattr(rp.time, "sleep", lambda _seconds: None)
    return merges


def test_a_merge_refused_for_the_rate_limit_is_asked_again(tmp_path, monkeypatch):
    """ae45afc9: #1114's gate had passed, the merge was refused once by GitHub's rate
    limit, and the release stopped there."""
    merges = merger(monkeypatch, [(RATE_LIMITED, "OPEN"), ("", "MERGED")])
    assert rp.merge_release_pr(tmp_path, 1114, "v0.11.145") == ""
    assert len(merges) == 2


def test_a_merge_counts_as_done_by_the_prs_state_not_gh_exit(tmp_path, monkeypatch):
    """A merge whose answer was lost still merged; the PR's state says so."""
    merger(monkeypatch, [("connection reset", "MERGED")])
    assert rp.merge_release_pr(tmp_path, 1114, "v0.11.145") == ""


def test_the_merge_and_its_state_read_stay_off_graphql(tmp_path, monkeypatch):
    """6de766a4: #1175's gate passed and `gh pr merge` was refused for thirty minutes on
    the GraphQL rate limit; REST's quota is separate."""
    merges = merger(monkeypatch, [("", "MERGED")])
    assert rp.merge_release_pr(tmp_path, 1175, "v0.11.150") == ""
    assert merges[0][:2] == ["gh", "api"]
    assert "repos/{owner}/{repo}/pulls/1175/merge" in merges[0]


def test_pr_merged_reads_rests_merged_flag_not_an_unreadable_answer(tmp_path, monkeypatch):
    answers = iter([{"state": "closed", "merged": True}, {"state": "closed"}, None])
    monkeypatch.setattr(rp, "_gh_json", lambda *_a: next(answers))
    assert rp.pr_merged(tmp_path, 1175) is True
    assert rp.pr_merged(tmp_path, 1175) is False
    assert rp.pr_merged(tmp_path, 1175) is False


def test_the_merged_release_branch_is_deleted_on_rest():
    argv = rp.delete_branch_argv("v0.0.2")
    assert argv[:4] == ["gh", "api", "-X", "DELETE"]
    assert argv[-1] == "repos/{owner}/{repo}/git/refs/heads/release/v0.0.2"


def test_a_merge_refused_for_any_other_reason_is_not_retried(tmp_path, monkeypatch):
    merges = merger(monkeypatch, [("Pull request is not mergeable", "OPEN")])
    assert rp.merge_release_pr(tmp_path, 1114, "v0.11.145") == "Pull request is not mergeable"
    assert len(merges) == 1


def test_a_rate_limited_merge_gives_up_at_the_refusal_deadline(tmp_path, monkeypatch):
    merger(monkeypatch, [(RATE_LIMITED, "OPEN")])
    clock = iter([0.0, rp.GH_REFUSED_TIMEOUT + 1])
    monkeypatch.setattr(rp.time, "monotonic", lambda: next(clock))
    assert rp.merge_release_pr(tmp_path, 1114, "v0.11.145") == RATE_LIMITED


def test_the_merge_step_stops_on_an_unreadable_rollup_under_its_own_name(tmp_path, monkeypatch):
    """The stop names gh's refusal, not the no-checks-at-all diagnosis."""
    monkeypatch.setattr(rp, "prepare_pr", lambda *_a: (1114, ""))
    monkeypatch.setattr(rp, "wait_for_checks", lambda *_a: None)
    monkeypatch.setattr(rp, "settled_rollup", lambda *_a: (None, RATE_LIMITED))
    stopped: list[str] = []
    monkeypatch.setattr(rp, "_stop", lambda message: stopped.append(message) or 1)
    monkeypatch.setattr(rp, "_run", lambda *_a, **_k: pytest.fail("must not merge"))

    assert rp.prepare_and_merge(tmp_path, "v9.9.9", "origin/green") == 1
    assert stopped == [f"not merging #1114 -- could not read its checks: {RATE_LIMITED}"]


def test_the_retry_is_bounded_by_the_deadline(tmp_path, monkeypatch):
    """Waiting on a settled rollup is now the only way out of the loop, so the deadline
    is the thing standing between a gate that never settles and a pipeline that never
    returns. It reports WAIT and stops, which a human can act on."""
    clock = iter([0.0, rp.CHECKS_APPEAR_TIMEOUT + 1.0])
    monkeypatch.setattr(rp.time, "monotonic", lambda: next(clock))
    calls = watcher(monkeypatch, watch_results=[1], rollups=[[]])

    rp.wait_for_checks(tmp_path, 256)

    assert len(calls) == 1


# --- reading the failures out of the artifact ---------------------------------


ARTIFACT_SAMPLE = """\
# source: devkit scripts/run-tests.py
=================================== FAILURES ===================================
_________________ test_fallback_devkit_ref_tracks_the_newest_tag _______________
    assert tag == new_project.FALLBACK_DEVKIT_REF
E   AssertionError: FALLBACK_DEVKIT_REF is 'v0.11.2' but devkit's newest tag is 'v0.11.1'
=========================== short test summary info ============================
FAILED tests/test_new_project.py::test_fallback_devkit_ref_tracks_the_newest_tag - Asse
"""


def test_the_failing_test_is_read_from_either_spelling():
    assert rp.failing_test_names(ARTIFACT_SAMPLE) == [rp.EXPECTED_RED_TEST]


def test_a_summary_line_is_enough_when_the_block_was_truncated():
    """`run-tests.py` caps each failure block, so a run with many failures can lose a
    banner and keep its summary line. Reading one source only would under-report --
    which here means merging on a failure list that was quietly incomplete."""
    capped = "... (60 lines total, truncated)\nFAILED tests/test_sweep.py::test_classify - X\n"
    assert rp.failing_test_names(capped) == ["test_classify"]


def test_a_parametrised_failure_keeps_its_case():
    text = "FAILED tests/test_ports.py::test_slot[carameli-8080] - AssertionError\n"
    assert rp.failing_test_names(text) == ["test_slot[carameli-8080]"]


def test_an_artifact_with_no_failures_names_nothing():
    assert rp.failing_test_names("") == []
    assert rp.failing_test_names("3 passed in 1.2s\n") == []


# --- odds and ends the executor depends on ------------------------------------


def test_the_pr_number_is_read_out_of_the_url_gh_prints():
    assert rp.pr_number_from_url("https://github.com/a/b/pull/173\n") == 173
    assert rp.pr_number_from_url("nothing useful") == 0


def test_the_run_id_is_read_from_the_failing_jobs_details_url():
    rollup = [
        check("other"),
        {
            "name": rp.GATE_TEST_JOB,
            "status": "COMPLETED",
            "conclusion": "FAILURE",
            "detailsUrl": "https://github.com/a/b/actions/runs/1234567/job/99",
        },
    ]
    assert rp.failed_run_id(Path("."), rollup) == 1234567


def test_the_plan_says_whether_consumers_will_be_upgraded():
    """The dry run is the only place the blast radius is stated before it happens, and
    "opens a PR in five repositories" is the part worth seeing first."""
    assert any("upgrade-project.py" in step for step in rp.plan_steps("v1.0.0", adopt=True))
    assert not any("upgrade-project.py" in step for step in rp.plan_steps("v1.0.0", adopt=False))


def test_the_plan_names_the_consumers_that_were_ticked():
    """Blast radius is the whole point of the dry run, so a narrowed run must not print
    the sentence a full one does. `every consumer` is the honest phrasing of `--all`."""
    narrowed = rp.plan_steps("v1.0.0", adopt=True, projects=["carameli", "data-lake"])
    step = next(s for s in narrowed if "upgrade-project.py" in s)
    assert "carameli, data-lake" in step
    assert "every consumer" not in step

    everywhere = next(s for s in rp.plan_steps("v1.0.0", adopt=True) if "upgrade-project.py" in s)
    assert "every consumer" in everywhere


# --- which consumers adopt: the checklist, not `--all` ------------------------


def test_an_unticked_checklist_still_reaches_every_consumer():
    """`--all` is what the scheduled pass wants and what this script did unconditionally
    before the picker existed: a release nobody is watching should reach every consumer,
    and only a human at the dropdown has a reason to narrow it."""
    assert rp.adoption_scope([]) == "--all"


def test_a_ticked_selection_is_one_argv_token():
    """`upgrade-project.py` takes the names as a positional, and `plan_command` drops
    empty arguments -- so a flag and a value could leave a dangling flag. One token."""
    assert rp.adoption_scope(["carameli", "data-lake"]) == "carameli,data-lake"


def test_the_run_never_spells_the_scope_a_second_time():
    """The scope appears three times -- the argv handed to `upgrade-project.py`, the dry
    run's plan, and the retry line printed when adoption fails -- and a retry naming a
    different scope from the run it retries is a remedy for something else. So
    `adoption_scope` is the only place `--all` is written."""
    source = inspect.getsource(rp.run_pipeline)
    assert "adoption_scope(" in source
    assert '"--all"' not in source

    step = next(
        s
        for s in rp.plan_steps("v1.0.0", adopt=True, projects=["carameli"])
        if "upgrade-project.py" in s
    )
    assert rp.adoption_scope(["carameli"]) in step


# --- what the adoption pass's exit means for the release ----------------------


def _owed_artifact(*extra) -> str:
    owed = up.unreleased_line(["scripts/hooks/toolchain.py"], "v0.11.62")
    return up.artifact_body("v0.11.62", False, [up.Outcome(up.RELEASE_SCOPED, 1, owed), *extra])


def test_main_moving_on_during_the_release_is_not_a_failed_release(capsys):
    """The regression (ledger 14539eb2). #629 merged while v0.11.62 was cut, every
    consumer's adoption PR opened, and the run still exited 1 as `STOPPED`, filed as a
    failed scheduled job, because the adoption pass flagged the release main now owed."""
    assert rp.adoption_outcome("v0.11.62", "--all", 1, _owed_artifact()) == 0
    out = capsys.readouterr()
    assert "STOPPED" not in out.err
    assert "next `--if-needed` run" in out.out


def test_an_all_adoption_that_exits_0_on_the_owed_release_still_says_so(capsys):
    """`--all` spares the owed release its exit 1 (`upgrade-project.run_code`), so the
    note has to come from the artifact, not from the code."""
    assert rp.adoption_outcome("v0.11.62", "--all", 0, _owed_artifact()) == 0
    assert "next `--if-needed` run" in capsys.readouterr().out


def test_a_checkout_that_failed_beside_the_owed_release_still_stops(capsys):
    failed = up.Outcome("carameli", 2, "upgrade: carameli -- pushed, but the PR failed")
    assert rp.adoption_outcome("v0.11.62", "--all", 2, _owed_artifact(failed)) == 1
    assert "adoption pass exited 2" in capsys.readouterr().err


def test_adoption_prs_github_would_not_open_are_the_daily_upgrades(capsys):
    """8a1e0b41: six consumers' PRs met HTTP 5xx and the release was filed as failed."""
    said = f"upgrade: radio -- {up.PR_FAILED}HTTP 502: Server Error"
    artifact = _owed_artifact(up.Outcome("radio", 2, said))
    assert rp.adoption_outcome("v0.11.101", "--all", 2, artifact) == 0
    assert "next daily upgrade run" in capsys.readouterr().out


def test_adoption_prs_a_spent_api_quota_kept_shut_are_the_daily_upgrades(capsys):
    """3cec6d3e: v0.11.125 adopted in four consumers, each PR refused with GraphQL's
    rate limit, and the release run was filed as failed. The quota lifts on its own."""
    said = [
        "error fetching labels: GraphQL: API rate limit already exceeded for user ID 1.",
        "error checking for existing pull request: GraphQL: API rate limit already "
        "exceeded for user ID 1.",
        "GraphQL: API rate limit already exceeded for user ID 1.",
    ]
    artifact = _owed_artifact(
        *(up.Outcome(f"p{n}", 2, f"upgrade: p{n} -- {up.PR_FAILED}{s}") for n, s in enumerate(said))
    )
    assert rp.adoption_outcome("v0.11.125", "--all", 2, artifact) == 0
    assert "next daily upgrade run" in capsys.readouterr().out


def test_an_adoption_that_left_no_artifact_stops(capsys):
    """A pass that crashed writes nothing; `run_pipeline` empties the file first so a
    previous run's owed-release verdict cannot stand in for this one."""
    assert rp.adoption_outcome("v0.11.62", "--all", 1, "") == 1
    assert "STOPPED" in capsys.readouterr().err


def test_a_clean_adoption_releases(capsys):
    assert rp.adoption_outcome("v0.11.62", "--all", 0, "") == 0
    assert "up for adoption in every checkout on this PC" in capsys.readouterr().out


def test_the_pipeline_clears_the_adoption_artifact_before_reading_it():
    source = inspect.getsource(rp.run_pipeline)
    cleared = source.index('write_artifact(upgrade.REPO_ROOT, "")')
    assert cleared < source.index("_run(command") < source.index("adoption_outcome(")


def test_an_unreadable_artifact_reads_as_empty(tmp_path):
    assert rp.read_text(tmp_path / "missing.log") == ""


def test_an_unreadable_tag_list_raises_rather_than_reading_as_none(tmp_path):
    """[] is `next_version`'s cue for a first release, so a git failure must not be it."""
    with pytest.raises(RuntimeError, match="fatal:"):
        rp.existing_tags(tmp_path / "no-such-directory")


def test_a_devkit_git_refuses_plans_no_first_release(tmp_path, capsys, monkeypatch):
    """The 2026-09-25 regression: the scheduled run met a checkout git refused for
    dubious ownership, read the refused `git tag --list` as no tags, and planned v0.1.0
    for a repo at v0.9.1 -- stopped only because the next git call failed too. It has
    to stop at the read, with git's words, before any plan is printed."""
    refusal = "fatal: detected dubious ownership in repository"

    def run(cmd, *_args, **_kwargs):
        # `gh --version` passes; every git call is refused, as it was that night.
        if cmd[0] == "git":
            return subprocess.CompletedProcess(cmd, 128, stdout="", stderr=refusal)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(rp, "_run", run)
    code = rp.main(["--if-needed", "--yes", "--devkit", str(tmp_path)])
    out, err = capsys.readouterr()
    assert code == 2
    assert f"could not read devkit's tags: {refusal}" in err
    assert "v0.1.0" not in out + err
    assert "no release tag exists yet" not in out + err


@pytest.mark.parametrize(
    ("code", "stdout", "stderr", "expected"),
    [
        (0, "v1.0.0\nv0.9.0\n", "", ""),
        (0, "v0.9.0\n", "", "reported success but v1.0.0 is not here after a fetch"),
        (128, "", "fatal: dubious ownership", "unreadable here: fatal: dubious ownership"),
    ],
)
def test_a_pushed_tag_is_confirmed_only_when_git_can_see_it(
    monkeypatch, code, stdout, stderr, expected
):
    """A tag list git refused is not "the tag is missing": the push may well have landed."""

    def run(cmd, *_args, **_kwargs):
        if cmd[-2:] == ["tag", "--list"]:
            return subprocess.CompletedProcess(cmd, code, stdout=stdout, stderr=stderr)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")  # the fetch

    monkeypatch.setattr(rp, "_run", run)
    missing = rp.tag_missing(Path("devkit"), "v1.0.0")
    assert (expected in missing) if expected else missing == ""


def _tag_step(monkeypatch, *, running=(), watch=0, tagged=False):
    """`run_pipeline` past its merge: a resume, on a `gh` and a `git` that answer as told."""
    calls = []
    runs = [{"databaseId": 7, "status": status} for status in running]

    def run(cmd, *_args, **_kwargs):
        calls.append(list(cmd))
        if cmd[:3] == ["gh", "run", "watch"]:
            return subprocess.CompletedProcess(cmd, watch, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(rp, "_run", run)
    monkeypatch.setattr(rp, "_gh_json", lambda *_args: runs)
    monkeypatch.setattr(rp, "main_fallback", lambda _devkit: "v1.0.0")
    monkeypatch.setattr(rp, "dispatch_tag_workflow", lambda *_args: (9, ""))
    monkeypatch.setattr(rp, "existing_tags", lambda _devkit: ["v1.0.0"] if tagged else [])
    return calls


def test_a_resume_while_another_machines_tag_run_is_going_leaves_it_to_that_run(monkeypatch):
    """28102da8: the 02:00 job fires on both workstations. desktop-ml5f3pj's merged the
    bump and dispatched the tag at 07:08; this one's read the bump on main with no tag
    yet, took that for a release to resume, and failed on "already exists" at 07:20. The
    gap between that merge and the tag has neither a PR nor a tag to see, only the run."""
    calls = _tag_step(monkeypatch, running=["in_progress", "completed"])
    assert rp.run_pipeline(Path("devkit"), "v1.0.0", True, None) == 0
    assert not [c for c in calls if c[:3] == ["gh", "run", "watch"]], "nothing of its own to watch"


def test_a_resume_with_no_tag_run_going_dispatches_its_own(monkeypatch):
    calls = _tag_step(monkeypatch, running=["completed"], watch=1)
    assert rp.run_pipeline(Path("devkit"), "v1.0.0", True, None) == 1
    assert ["gh", "run", "watch", "9", "--exit-status"] in calls


def test_a_tag_run_that_lost_to_another_pushing_the_same_tag_is_no_failure(monkeypatch, capsys):
    """Two runs dispatched inside the same seconds both pass the check above, and the
    loser's run fails on "releases are immutable" with the release it wanted cut."""
    _tag_step(monkeypatch, watch=1, tagged=True)
    assert rp.run_pipeline(Path("devkit"), "v1.0.0", True, None) == 0
    assert "another run pushed v1.0.0" in capsys.readouterr().out


@pytest.mark.parametrize("root", [None, Path("projects")], ids=["unnamed", "named"])
def test_the_adoption_pass_is_handed_the_root_never_a_workspace_file(monkeypatch, tmp_path, root):
    calls = []

    class Upgrade:
        REPO_ROOT = tmp_path
        ARTIFACT = Path("upgrade.log")

        @staticmethod
        def write_artifact(_root, _text):
            return None

    monkeypatch.setattr(rp, "main_fallback", lambda _devkit: "v1.0.0")
    monkeypatch.setattr(rp, "tag_run_in_flight", lambda _devkit: None)
    monkeypatch.setattr(rp, "push_tag", lambda *_args: None)
    monkeypatch.setattr(rp, "upgrade_module", lambda: Upgrade)
    monkeypatch.setattr(rp, "read_text", lambda _path: "")
    monkeypatch.setattr(rp, "adoption_outcome", lambda *_args: 0)
    monkeypatch.setattr(
        rp,
        "_run",
        lambda cmd, *_a, **_k: calls.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0),
    )
    assert rp.run_pipeline(Path("devkit"), "v1.0.0", True, root) == 0
    [command] = calls
    assert "--workspace" not in command
    assert (command[-2:] == ["--root", str(root)]) if root else "--root" not in command


def test_the_root_is_parsed_as_given_and_the_retired_workspace_flag_is_refused(tmp_path):
    parse = rp.build_parser().parse_args
    assert parse(["--root", str(tmp_path)]).root == tmp_path
    assert parse([]).root is None
    with pytest.raises(SystemExit) as refused:
        parse(["--workspace", str(tmp_path / "w")])
    assert refused.value.code == 2


def test_push_tag_goes_on_only_once_the_tag_landed(monkeypatch):
    _tag_step(monkeypatch, tagged=True)
    assert rp.push_tag(Path("devkit"), "v1.0.0") is None
    _tag_step(monkeypatch, tagged=False)
    assert rp.push_tag(Path("devkit"), "v1.0.0") == 1, "a green run with no tag to show for it"
    monkeypatch.setattr(rp, "dispatch_tag_workflow", lambda *_args: (0, "HTTP 403"))
    assert rp.push_tag(Path("devkit"), "v1.0.0") == 2


def test_a_tag_run_that_failed_with_no_tag_is_still_stopped(monkeypatch, capsys):
    _tag_step(monkeypatch, watch=1, tagged=False)
    assert rp.run_pipeline(Path("devkit"), "v1.0.0", True, None) == 1
    assert "v1.0.0 was NOT pushed" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (None, 0),
        ([], 0),
        ([{"databaseId": 3, "status": "completed"}], 0),
        ([{"databaseId": 3, "status": "completed"}, {"databaseId": 4, "status": "queued"}], 4),
    ],
)
def test_a_tag_run_in_flight_is_any_release_run_not_completed(monkeypatch, answer, expected):
    monkeypatch.setattr(rp, "_gh_json", lambda *_args: answer)
    assert rp.tag_run_in_flight(Path("devkit")) == expected


def test_the_default_branch_gate_is_run_again_once_the_tag_exists(monkeypatch):
    """The merge's gate runs before the tag is pushed, so `test_fallback_devkit_ref_tracks
    _the_newest_tag` fails there by construction: v0.11.31 left main red on GitHub until
    the next push, and only the pass's release-red exemption read it as green."""
    calls = []

    def run(cmd, *_args, **_kwargs):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(rp, "_run", run)
    said = rp.regate_default_branch(Path("devkit"), "main")
    assert calls == [["gh", "workflow", "run", rp.gate_evidence.GATE_WORKFLOW, "--ref", "main"]]
    assert "re-ran" in said and "main" in said


def test_a_regate_that_cannot_be_dispatched_is_said_and_does_not_fail_the_release(monkeypatch):
    def run(cmd, *_args, **_kwargs):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="HTTP 403: forbidden")

    monkeypatch.setattr(rp, "_run", run)
    said = rp.regate_default_branch(Path("devkit"), "main")
    assert "could not re-run" in said and "HTTP 403" in said


def test_the_release_regates_right_after_confirming_the_tag():
    source = Path(rp.__file__).read_text(encoding="utf-8")
    tagged = source.index("if missing := tag_missing(devkit, version):")
    assert source.index("regate_default_branch(devkit", tagged) < source.index(
        "if not adopt:", tagged
    )


def test_the_projects_flag_reads_through_upgrade_projects_splitter():
    """`--projects` defaults to every consumer and reads through the same splitter
    `upgrade-project.py`'s positional does, so the two cannot disagree on a list."""
    assert rp.build_parser().parse_args([]).projects == ""
    parsed = rp.build_parser().parse_args(["--projects=carameli,data-lake"])
    assert rp.upgrade_module().project_selection(parsed.projects) == ["carameli", "data-lake"]


def test_upgrade_project_is_loaded_once_so_a_checkout_that_moves_cannot_mix_versions():
    """`main` loads it as it starts; a load after the gate waits would read the new file
    over the old modules, as 7e6d7173's late import did."""
    assert rp.upgrade_module() is rp.upgrade_module()


# --- the seams between this script and the two files that quote it ------------


def test_the_remedy_upgrade_project_prints_is_this_scripts_cli():
    """`upgrade-project.py` tells its reader to run this, in a string it cannot check.
    A remedy printed in one file and implemented in another is the pairing that goes
    stale in silence -- nothing runs the sentence, so nothing reports it."""
    tokens = up.RELEASE_COMMAND.split()
    assert tokens[0] == "python"
    assert (REPO_ROOT / tokens[1]).is_file()
    args = rp.build_parser().parse_args(tokens[2:])
    assert args.level == "patch"
    assert args.dry_run is False


def test_the_task_upgrade_project_names_is_the_task_that_exists():
    """Same pairing, other half: the artifact tells the reader to click a task by name,
    and `ACTIONS` is what decides that name."""
    assert devkit_project.ACTIONS["release"].label == up.RELEASE_TASK
    assert devkit_project.ACTIONS["release"].script == "scripts/release-pipeline.py"


def test_the_release_task_is_scoped_to_devkit_alone():
    """A release is devkit's own act. Unscoped, the action would be offered for every
    checkout in the picker and would cut a devkit release from whichever one was
    chosen -- the same class of mistake `reclaim` and `preview` are scoped against."""
    assert devkit_project.ACTIONS["release"].projects == devkit_project.DEVKIT_ONLY


# --- the trigger predicate ------------------------------------------------------
#
# `--if-needed` is what turns a click into a nightly job, and the whole of its judgement
# is `deliverable_changes`. Pure and tested from filename lists rather than from a
# repository, because the question "would tonight cut a release?" has to be answerable
# without putting a checkout into a particular state.

VENDORED = [
    "scripts/hooks/enforce-capped-bash.py",
    "scripts/hooks/harness_config.py",
    "scripts/sync-devkit.py",
    ".claude/rules/engineering.md",
]


def test_a_vendored_change_is_deliverable_only_by_a_release():
    """The state that made `sync-devkit.py --check` red in all five consumers at once:
    the fix is merged, devkit's CI is green, and no tag carries it."""
    changed = ["scripts/hooks/enforce-capped-bash.py", "README.md"]
    assert rp.deliverable_changes(changed, VENDORED) == ["scripts/hooks/enforce-capped-bash.py"]


def test_devkits_own_changes_are_not_a_reason_to_release():
    """The half that makes a nightly cadence affordable. A doc fix, a test and a
    generator change reach no consumer, so tagging them spends a release and an adoption
    PR per project to deliver nothing anyone can run."""
    changed = [
        "README.md",
        "tests/test_release_pipeline.py",
        "scripts/new-project.py",
        "scripts/release-pipeline.py",
        ".github/workflows/pr-gate.yml",
    ]
    assert rp.deliverable_changes(changed, VENDORED) == []


def test_the_published_pre_commit_channel_counts_too():
    """The tier `MANIFEST` does not cover, and the one a predicate written from the
    vendored list alone would miss entirely. A consumer reaches these files by pinning a
    `rev`, so they are unreachable until a tag exists -- which is how a generated project
    once asked for hook ids its pinned tag could not serve."""
    assert rp.deliverable_changes(["scripts/precommit/devkit_drift.py"], VENDORED) == [
        "scripts/precommit/devkit_drift.py"
    ]
    assert rp.deliverable_changes([".pre-commit-hooks.yaml"], VENDORED) == [
        ".pre-commit-hooks.yaml"
    ]


def test_devkits_own_pre_commit_wiring_is_not_published():
    """`.pre-commit-config.yaml` sits beside the published file and reaches nobody --
    devkit wires its own hooks as `repo: local`. A prefix match on `.pre-commit` would
    release for an edit to it."""
    assert rp.deliverable_changes([".pre-commit-config.yaml"], VENDORED) == []


def test_a_directory_entry_matches_what_is_under_it_and_not_a_lookalike():
    assert rp.in_published_channel("scripts/precommit/_loader.py")
    assert not rp.in_published_channel("scripts/precommit_helpers.py")
    assert not rp.in_published_channel("scripts/precommit")


def test_windows_path_separators_do_not_hide_a_deliverable_change():
    """`git diff --name-only` answers in forward slashes, but nothing in this pipeline
    guarantees its caller does -- and a separator mismatch would read as "quiet night"."""
    assert rp.deliverable_changes([r"scripts\hooks\harness_config.py"], VENDORED) == [
        "scripts/hooks/harness_config.py"
    ]


def test_the_result_is_deduplicated_and_ordered():
    """It is printed into the artifact as the reason the job fired, so it has to read
    the same way twice."""
    changed = ["scripts/sync-devkit.py", "scripts/sync-devkit.py", ".pre-commit-hooks.yaml"]
    assert rp.deliverable_changes(changed, VENDORED) == [
        ".pre-commit-hooks.yaml",
        "scripts/sync-devkit.py",
    ]


def test_blank_lines_in_a_diff_are_not_files():
    assert rp.deliverable_changes(["", "   ", "scripts/sync-devkit.py"], VENDORED) == [
        "scripts/sync-devkit.py"
    ]


def test_an_unreadable_checkout_answers_nothing_owed(tmp_path):
    """Best-effort by design, and biased towards the quiet answer: a false negative
    costs a night's delay and the nightly upgrade pass still reports that a release is
    owed, while a false positive would cut one from a state this could not read."""
    assert rp.release_needed(tmp_path, "v0.11.1") == []


def test_the_flag_that_carries_the_predicate_exists_and_is_off_by_default():
    """A click releases what it was asked to release; only the scheduled pass asks the
    question first."""
    assert rp.build_parser().parse_args([]).if_needed is False
    assert rp.build_parser().parse_args(["--if-needed"]).if_needed is True


# --- the console discipline the scheduled caller needs --------------------------


def test_every_spawn_carries_the_no_window_flag():
    """Asserted here as well as in `test_scheduled_jobs.py` because this module's single
    spawn site is the thing that makes the blanket rule cheap: one keyword, not a rule
    every future `gh` call has to remember."""
    source = (REPO_ROOT / "scripts" / "release-pipeline.py").read_text(encoding="utf-8")
    assert "creationflags=NO_WINDOW" in source


def test_a_streaming_child_is_handed_the_callers_handles(tmp_path, monkeypatch):
    """The other half of the flag: it gives the child a console of its own, so a
    non-capturing child writes there instead of into `log-wrap.py`'s pipe. Without this
    the nightly artifact would say `# exit: 0` and nothing else."""
    handle = (tmp_path / "out.txt").open("w", encoding="utf-8")
    monkeypatch.setattr(rp.sys, "stdout", handle)
    monkeypatch.setattr(rp.sys, "stderr", handle)
    try:
        assert rp.inherited_streams() == {"stdout": handle, "stderr": handle}
    finally:
        handle.close()


def test_a_stream_with_no_descriptor_is_left_to_inherit(monkeypatch):
    """`None` under a bare `pythonw.exe`, a capture object under pytest. Both would
    raise if handed to `subprocess`."""

    class Captured:
        def fileno(self):
            raise OSError("not a real descriptor")

    monkeypatch.setattr(rp.sys, "stdout", None)
    monkeypatch.setattr(rp.sys, "stderr", Captured())
    assert rp.inherited_streams() == {}


# --- what the predicate reads, before it judges it ------------------------------
#
# `deliverable_changes` above is pure and thoroughly covered; these two are the halves
# that go out to the repository for its arguments, and a wrong answer from either is a
# release that does not fire (or fires nightly) with nothing in the log to say why.


def test_the_vendored_list_is_the_manifest_and_not_a_second_spelling_of_it():
    """Two lists of "what is vendored" would agree until the day one of them was the
    reason a release did not fire. This one is the manifest's owner, read through it."""
    paths = rp.vendored_paths()
    assert paths == list(up.manifest_paths())
    assert "scripts/sync-devkit.py" in paths


def test_changes_since_a_tag_are_the_ones_the_default_branch_carries(tmp_path):
    """The diff is `tag..origin/<default>`, not `tag..HEAD`: the pipeline runs from a
    checkout whose local branch may be anywhere, and the question is what *main* has."""
    run = _a_repo(tmp_path)
    (tmp_path / "released.py").write_text("", encoding="utf-8")
    run("add", "-A")
    run("commit", "-m", "released")
    run("tag", "v0.0.1")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "sync-devkit.py").write_text("", encoding="utf-8")
    run("add", "-A")
    run("commit", "-m", "unreleased")
    run("update-ref", "refs/remotes/origin/main", "HEAD")
    run("checkout", "--quiet", "-b", "somewhere-else")

    assert rp.changed_since_tag(tmp_path, "v0.0.1") == ["scripts/sync-devkit.py"]


def test_a_tag_the_checkout_does_not_have_answers_nothing_rather_than_raising(tmp_path):
    """`git diff` exits non-zero on an unknown revision, and the caller's contract is
    best-effort: a night this cannot read is a night that does not release."""
    run = _a_repo(tmp_path)
    (tmp_path / "a.py").write_text("", encoding="utf-8")
    run("add", "-A")
    run("commit", "-m", "only commit")
    run("update-ref", "refs/remotes/origin/main", "HEAD")

    assert rp.changed_since_tag(tmp_path, "v9.9.9") == []


def test_a_directory_that_is_not_a_checkout_answers_nothing(tmp_path):
    assert rp.changed_since_tag(tmp_path, "v0.0.1") == []


def test_what_is_owed_is_what_green_carries_and_never_what_main_alone_does(tmp_path):
    """Main's tip may be red; a release is cut from `green`, so that is what it owes."""
    run = _a_repo(tmp_path)
    run("commit", "--allow-empty", "-m", "first")
    (tmp_path / "released.py").write_text("", encoding="utf-8")
    run("add", "-A")
    run("commit", "-m", "base")
    run("commit", "--allow-empty", "-m", "Release v0.0.1")
    run("tag", "v0.0.1")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "sync-devkit.py").write_text("", encoding="utf-8")
    run("add", "-A")
    run("commit", "-m", "judged green")
    run("update-ref", "refs/remotes/origin/green", "HEAD")
    (tmp_path / ".pre-commit-hooks.yaml").write_text("", encoding="utf-8")
    run("add", "-A")
    run("commit", "-m", "red on main")
    run("update-ref", "refs/remotes/origin/main", "HEAD")

    assert rp.release_base(tmp_path) == rp.release.GREEN
    assert rp.changed_since_tag(tmp_path, "v0.0.1", rp.release.GREEN) == ["scripts/sync-devkit.py"]
    assert rp.release_needed(tmp_path, "v0.0.1") == ["scripts/sync-devkit.py"]
    run("update-ref", "refs/remotes/origin/green", "v0.0.1~2")
    assert rp.release_needed(tmp_path, "v0.0.1") == [], "a green behind the release owes nothing"


def test_a_release_waits_a_week_unless_a_commit_asks_for_it_now(tmp_path):
    run = _a_repo(tmp_path)
    run("commit", "--allow-empty", "-m", "Release v0.0.1")
    run("tag", "v0.0.1")
    now = _dt.datetime.now(_dt.UTC)
    run("commit", "--allow-empty", "-m", "Tidy\n\nNo Release: now in a sentence counts.")
    assert "weekly" in rp.not_due(tmp_path, "v0.0.1", "HEAD", now)
    assert rp.not_due(tmp_path, "v0.0.1", "HEAD", now + rp.RELEASE_EVERY) == ""
    run("commit", "--allow-empty", "-m", "Fix the gate\n\nradio is red on it.\n\nRelease: now")
    assert rp.not_due(tmp_path, "v0.0.1", "HEAD", now) == ""
    assert rp.not_due(tmp_path, "v9.9.9", "HEAD", now) == "", "an unreadable tag holds nothing"


# --- what a failed prepare leaves behind --------------------------------------
#
# A release branch that survives a run nobody can see is a wall, not a resumption
# point: `worktree add -b` refuses to reuse it, so one failed push at 2am stopped
# every nightly pass until someone deleted the ref by hand. These go through a real
# repository with a real `origin` -- the behaviour under test is what the plumbing
# does to a *ref* when a step fails, which a stubbed `git` would only assert about
# itself.


def test_a_failed_push_takes_its_branch_with_it(tmp_path):
    """The reason the pipeline could wedge: the bump commit exists, the push does not,
    and the branch outlives both."""
    devkit, _, run = _a_devkit_with_origin(tmp_path)
    run("remote", "set-url", "origin", str(tmp_path / "gone.git"))

    notes: list[str] = []
    ok, detail = rel.prepare(devkit, "v0.0.2", _git_run, notes.append)

    assert not ok
    assert "push" in detail
    assert not rel.local_branch_exists(devkit, "release/v0.0.2", _git_run)


def test_a_push_the_gate_refused_says_what_the_gate_said(tmp_path):
    """pre-commit prints a hook's findings on stdout, and git's own line on stderr is
    only "failed to push some refs" -- which was the whole of the v0.11.26 report, with
    the failing test named nowhere and the worktree holding its artifact deleted."""
    devkit, _, _ = _a_devkit_with_origin(tmp_path)

    def refusing_push(cmd, env=None):
        if "push" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                1,
                stdout="push-gate: tests failed (exit 1)\nFAILED tests/test_x.py::t\n",
                stderr="error: failed to push some refs to 'origin'\n",
            )
        return _git_run(cmd, env)

    ok, detail = rel.prepare(devkit, "v0.0.2", refusing_push, lambda _n: None)

    assert not ok
    assert "FAILED tests/test_x.py::t" in detail
    assert "failed to push some refs" in detail


def test_a_refused_push_keeps_the_gates_artifact_the_worktree_took_with_it(tmp_path):
    """The rest of the v0.11.26 report, and all of v0.11.31's: the gate's stdout says
    only "details in logs\\test-failures.log", and that file lived in the throwaway
    worktree the `finally` deletes -- so the failing test was named nowhere that
    survived the run, and three recurrences were triaged blind."""
    devkit, _, _ = _a_devkit_with_origin(tmp_path)
    (devkit / rel.SALVAGE_DIR).mkdir(parents=True)
    (devkit / rel.SALVAGE_DIR / "stale.log").write_text("an older run\n", encoding="utf-8")

    def refusing_push(cmd, env=None):
        if "push" in cmd:
            logs = Path(cmd[cmd.index("-C") + 1]) / "logs"
            logs.mkdir(exist_ok=True)
            (logs / "test-failures.log").write_text(
                "FAILED tests/test_x.py::test_red - assert 1 == 2\n", encoding="utf-8"
            )
            (logs / "lint-errors.log").write_text("", encoding="utf-8")
            return subprocess.CompletedProcess(
                cmd, 1, stdout="run-tests: FAILED -- details in logs\\test-failures.log\n"
            )
        return _git_run(cmd, env)

    ok, detail = rel.prepare(devkit, "v0.0.2", refusing_push, lambda _n: None)

    assert not ok
    assert "FAILED tests/test_x.py::test_red" in detail
    assert "logs/release-prepare/test-failures.log" in detail
    kept = sorted(p.name for p in (devkit / rel.SALVAGE_DIR).iterdir())
    assert kept == ["test-failures.log"]  # the empty one is no evidence; the stale one is gone


def test_salvage_cuts_a_long_artifact_in_the_detail_but_keeps_it_whole(tmp_path):
    tree, devkit = tmp_path / "tree", tmp_path / "devkit"
    (tree / "logs").mkdir(parents=True)
    body = "\n".join(f"line {n}" for n in range(rel.SALVAGE_EXCERPT_LINES + 5))
    (tree / "logs" / "test-failures.log").write_text(body, encoding="utf-8")

    said = rel.salvage_artifacts(tree, devkit)

    assert f"line {rel.SALVAGE_EXCERPT_LINES - 1}" in said
    assert f"line {rel.SALVAGE_EXCERPT_LINES}\n" not in said
    assert "5 more line(s) in logs/release-prepare/test-failures.log" in said
    kept = (devkit / rel.SALVAGE_DIR / "test-failures.log").read_text(encoding="utf-8")
    assert kept == body


def test_salvage_of_a_tree_that_wrote_nothing_says_nothing(tmp_path):
    assert rel.salvage_artifacts(tmp_path / "no-such-tree", tmp_path / "devkit") == ""


def test_the_release_push_skips_the_local_push_gate_and_only_the_push(tmp_path):
    """v0.11.26 and v0.11.31 were each stopped by a local red of `devkit-push-gate` that
    no rerun of the same commit reproduced -- while the pipeline's next step waits for
    the same suite in CI anyway, with its artifact. The push skips the hook, as every
    other push the fix pass makes does; the commit keeps its hooks."""
    devkit, _, _ = _a_devkit_with_origin(tmp_path)
    seen: dict[str, str | None] = {}

    def recording(cmd, env=None):
        step = next((s for s in ("commit", "push") if s in cmd), "other")
        seen.setdefault(step, None if env is None else env.get("SKIP"))
        return _git_run(cmd, env)

    ok, detail = rel.prepare(devkit, "v0.0.2", recording, lambda _n: None)

    assert ok, detail
    assert rel.SKIP_PUSH_GATE in (seen["push"] or "").split(",")
    assert seen["commit"] is None


def test_push_env_adds_to_a_skip_list_rather_than_replacing_it():
    assert rel.push_env({"SKIP": "ruff,mypy", "X": "1"}) == {
        "SKIP": f"ruff,mypy,{rel.SKIP_PUSH_GATE}",
        "X": "1",
    }
    assert rel.push_env({})["SKIP"] == rel.SKIP_PUSH_GATE
    assert rel.push_env({"SKIP": rel.SKIP_PUSH_GATE})["SKIP"] == rel.SKIP_PUSH_GATE


def test_the_pipelines_runner_hands_env_to_the_child(monkeypatch):
    """`prepare` reaches git through `_run`; an `env=` it dropped would skip nothing."""
    calls: list[dict] = []
    monkeypatch.setattr(
        rp.subprocess, "run", lambda *a, **kw: calls.append(kw) or subprocess.CompletedProcess(a, 0)
    )

    rp._run(["git", "status"], env={"SKIP": "x"})

    assert calls[0]["env"] == {"SKIP": "x"}


def test_the_pipelines_runner_closes_a_quote_left_open_in_path(monkeypatch):
    """aaf27352: a release run by hand has no `log-wrap.py` above it to close the quote,
    and with it open `gh` cannot find the git it needs to open the PR."""
    calls: list[dict] = []
    monkeypatch.setattr(
        rp.subprocess, "run", lambda *a, **kw: calls.append(kw) or subprocess.CompletedProcess(a, 0)
    )
    monkeypatch.setattr(rp.sweep, "closed_path", lambda env: {"PATH": "closed"})

    rp._run(["gh", "pr", "create"])

    assert calls[0]["env"] == {"PATH": "closed"}


def test_a_prepare_that_pushed_keeps_the_branch_the_pr_is_opened_from(tmp_path):
    """The other half of the same `finally`: `gh pr create --head` resolves the local
    ref, so a successful run must not clean it up."""
    devkit, _, _ = _a_devkit_with_origin(tmp_path)

    notes: list[str] = []
    ok, detail = rel.prepare(devkit, "v0.0.2", _git_run, notes.append)

    assert (ok, detail) == (True, "release/v0.0.2")
    assert rel.local_branch_exists(devkit, "release/v0.0.2", _git_run)
    assert rel.pushed_to_origin(devkit, "release/v0.0.2", _git_run) is True


def test_a_prepare_that_could_not_bump_leaves_no_branch_either(tmp_path):
    """Every exit from the worktree except the pushed one has to clear the ref, not
    just the push -- an unrecognisable `new-project.py` wedged it the same way."""
    devkit, _, run = _a_devkit_with_origin(tmp_path)
    (devkit / "scripts" / "new-project.py").write_text("nothing here\n", encoding="utf-8")
    run("commit", "-am", "drop the constant")
    run("push", "--quiet", "origin", "HEAD:main")
    run("fetch", "--quiet", "origin")

    notes: list[str] = []
    ok, detail = rel.prepare(devkit, "v0.0.2", _git_run, notes.append)

    assert not ok
    assert rel.FALLBACK_CONST in detail
    assert not rel.local_branch_exists(devkit, "release/v0.0.2", _git_run)


def test_a_stale_unpushed_branch_is_discarded_so_the_run_can_proceed(tmp_path):
    """The recovery for a branch stranded by a run that predates the fix, or by a kill
    that skipped the `finally` altogether."""
    devkit, _, run = _a_devkit_with_origin(tmp_path)
    run("branch", "release/v0.0.2", "origin/main")

    cleared, note = rel.discard_stale_branch(devkit, "release/v0.0.2", _git_run)

    assert cleared
    assert "release/v0.0.2" in note
    assert not rel.local_branch_exists(devkit, "release/v0.0.2", _git_run)


def test_a_worktree_still_holding_the_stale_branch_is_released_too(tmp_path):
    """The other half of the same wall, and the half that survives a KILL.

    `prepare` cuts its release branch in a throwaway worktree. A run that returns takes
    it with it; a run that is *killed* -- OOM, a closed terminal -- does not, and git
    refuses to delete a branch a worktree holds. So dropping the ref alone left
    `--yes` failing with "cannot delete branch 'release/vX.Y.Z' used by worktree at
    <temp path>" on every later pass: the same three-nights-running stall this function
    exists to end, reached through the other door. Hit for real cutting v0.11.19, when
    the run was killed for memory mid-prepare.
    """
    devkit, _, run = _a_devkit_with_origin(tmp_path)
    held = tmp_path / "scratch" / "release-v0.0.2"
    run("worktree", "add", "-b", "release/v0.0.2", str(held), "origin/main")
    assert rel.local_branch_exists(devkit, "release/v0.0.2", _git_run)

    cleared, note = rel.discard_stale_branch(devkit, "release/v0.0.2", _git_run)

    assert cleared, note
    assert not rel.local_branch_exists(devkit, "release/v0.0.2", _git_run)
    assert not held.exists()
    assert "worktree" in note, note


def test_the_worktree_holding_a_branch_is_found_by_ref_not_by_path(tmp_path):
    """The lookup is over `git worktree list --porcelain`, whose records name the branch
    as a full ref. Matching on anything looser would release the wrong checkout."""
    devkit, _, run = _a_devkit_with_origin(tmp_path)
    held = tmp_path / "scratch" / "release-v0.0.2"
    run("worktree", "add", "-b", "release/v0.0.2", str(held), "origin/main")

    found = rel.worktree_holding(devkit, "release/v0.0.2", _git_run)

    assert Path(found).resolve() == held.resolve()
    # A branch no worktree holds answers empty rather than guessing at the main one.
    assert rel.worktree_holding(devkit, "release/v9.9.9", _git_run) == ""


def test_a_branch_that_reached_origin_is_never_discarded(tmp_path):
    """Pushed with no open PR is a state with two plausible remedies and no safe guess:
    deleting the local ref would hide work that escaped this checkout."""
    devkit, _, run = _a_devkit_with_origin(tmp_path)
    run("branch", "release/v0.0.2", "origin/main")
    run("push", "--quiet", "origin", "release/v0.0.2")

    cleared, reason = rel.discard_stale_branch(devkit, "release/v0.0.2", _git_run)

    assert not cleared
    assert "on origin" in reason
    assert rel.local_branch_exists(devkit, "release/v0.0.2", _git_run)


def test_an_unreachable_origin_is_not_read_as_never_pushed(tmp_path):
    """The failure that strands a branch is usually the network, so the run that finds
    one is the likeliest to be offline -- and 'origin said no such branch' and 'origin
    did not answer' must not collapse into a delete."""
    devkit, _, run = _a_devkit_with_origin(tmp_path)
    run("branch", "release/v0.0.2", "origin/main")
    run("remote", "set-url", "origin", str(tmp_path / "gone.git"))

    cleared, reason = rel.discard_stale_branch(devkit, "release/v0.0.2", _git_run)

    assert not cleared
    assert "could not be reached" in reason
    assert rel.local_branch_exists(devkit, "release/v0.0.2", _git_run)


def test_no_stale_branch_is_not_a_refusal_and_says_nothing(tmp_path):
    """The ordinary path runs this too, so it has to be silent when there is nothing to
    report -- an empty note is what keeps it off the log."""
    devkit, _, _ = _a_devkit_with_origin(tmp_path)

    assert rel.discard_stale_branch(devkit, "release/v0.0.2", _git_run) == (True, "")


def test_a_discarded_branch_is_reported_rather_than_done_silently(tmp_path):
    """Recutting a release branch is the kind of housekeeping that has to appear in
    `logs/devkit-cut-release.log`: it is the only trace that the previous night's run
    got as far as a commit."""
    devkit, _, run = _a_devkit_with_origin(tmp_path)
    run("branch", "release/v0.0.2", "origin/main")
    notes: list[str] = []

    ok, _ = rel.prepare(devkit, "v0.0.2", _git_run, notes.append)

    assert ok
    assert [note for note in notes if "discarded the stale unpushed" in note]


def test_the_clear_out_happens_before_the_worktree_is_cut(tmp_path):
    """The wiring, not the helper. `prepare` is reached only once `run_pipeline` has
    found no PR to resume from, and it has to clear the ref *before* `worktree add -b`
    is the thing that fails on it."""
    source = inspect.getsource(rel.prepare)

    assert source.index("discard_stale_branch(devkit, branch, run)") < source.index(
        '"worktree", "add"'
    ), "the worktree is cut before the ref is cleared"
    assert "release.prepare(devkit, version, _run, _say, base)" in inspect.getsource(rp.prepare_pr)
    assert "prepare_pr(devkit, version, base)" in inspect.getsource(rp.prepare_and_merge)
    assert "prepare_and_merge(devkit, version, release_base(devkit))" in inspect.getsource(
        rp.run_pipeline
    )


# --- a push that never got its PR ---------------------------------------------
#
# 2026-10-06: the nightly run pushed release/v0.11.50, then died in the temp-directory
# cleanup on a `.pyd` some process still held -- before `gh pr create`. Every later run
# then refused "release/v0.11.50 is on origin but has no open PR", and the release
# stalled on a branch that was exactly what the next run would have pushed.


def test_a_file_the_cleanup_cannot_delete_does_not_undo_a_pushed_release(tmp_path, monkeypatch):
    """The crash itself: `TemporaryDirectory` raised out of `prepare` after the push, so
    the pipeline never reached the PR. A held file is simulated portably -- POSIX would
    delete an open one -- by refusing its unlink, as Windows refused `_yaml.pyd`."""
    devkit, _, _ = _a_devkit_with_origin(tmp_path)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(rel.tempfile, "tempdir", str(scratch))
    real_unlink = os.unlink

    def held(path, *args, **kwargs):
        if str(path).endswith("held.pyd"):
            raise PermissionError(13, "Access is denied", str(path))
        return real_unlink(path, *args, **kwargs)

    def run(cmd, env=None):
        if "remove" in cmd:  # `git worktree remove --force` meets the same lock
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Permission denied")
        result = _git_run(cmd, env)
        if "push" in cmd:
            (Path(cmd[cmd.index("-C") + 1]) / "held.pyd").write_bytes(b"")
        return result

    monkeypatch.setattr(os, "unlink", held)
    ok, detail = rel.prepare(devkit, "v0.0.2", run, lambda _n: None)
    monkeypatch.undo()

    assert (ok, detail) == (True, "release/v0.0.2")
    assert rel.pushed_to_origin(devkit, "release/v0.0.2", _git_run) is True


def test_the_release_worktree_is_cut_without_a_venv(tmp_path):
    """The `.pyd` was in a `.venv` the global `post-checkout` hook built for a one-line
    bump. The add carries the hook's opt-out, spelled as the hook spells it."""
    devkit, _, _ = _a_devkit_with_origin(tmp_path)
    seen: dict[str, str | None] = {}

    def recording(cmd, env=None):
        if "add" in cmd:
            seen["add"] = None if env is None else env.get(rel.SKIP_PROVISION_VAR)
        return _git_run(cmd, env)

    ok, detail = rel.prepare(devkit, "v0.0.2", recording, lambda _n: None)

    assert ok, detail
    assert seen["add"] == "1"
    assert rel.SKIP_PROVISION_VAR == worktree_env.SKIP_PROVISION_VAR
    assert rel.unprovisioned_env({"X": "1"}) == {"X": "1", rel.SKIP_PROVISION_VAR: "1"}


def test_a_push_prepare_made_is_resumable(tmp_path):
    devkit, _, _ = _a_devkit_with_origin(tmp_path)
    ok, detail = rel.prepare(devkit, "v0.0.2", _git_run, lambda _n: None)
    assert ok, detail

    assert rel.unresumable(devkit, "v0.0.2", _git_run) == ""


def test_a_branch_that_is_not_on_origin_is_not_resumable(tmp_path):
    devkit, _, _ = _a_devkit_with_origin(tmp_path)

    assert rel.unresumable(devkit, "v0.0.2", _git_run) == "not on origin"


def test_a_pushed_branch_with_no_bump_is_not_resumable(tmp_path):
    """The shape `test_a_branch_that_reached_origin_is_never_discarded` builds: pushed,
    but nothing in it is a bump. Resuming would open a PR releasing nothing."""
    devkit, _, run = _a_devkit_with_origin(tmp_path)
    run("push", "--quiet", "origin", "origin/main:refs/heads/release/v0.0.2")

    assert "0 commit(s)" in rel.unresumable(devkit, "v0.0.2", _git_run)


def test_a_pushed_branch_carrying_other_work_is_not_resumable(tmp_path):
    """Somebody's change rode along: that branch is theirs, not a stranded bump."""
    devkit, _, run = _a_devkit_with_origin(tmp_path)
    run("checkout", "--quiet", "-b", "release/v0.0.2", "origin/main")
    target = devkit / "scripts" / "new-project.py"
    target.write_text(f'{rel.FALLBACK_CONST} = "v0.0.2"\n', encoding="utf-8")
    (devkit / "other.py").write_text("", encoding="utf-8")
    run("add", "-A")
    run("commit", "-m", "Release v0.0.2")
    run("push", "--quiet", "origin", "release/v0.0.2")

    assert "changes more than" in rel.unresumable(devkit, "v0.0.2", _git_run)


def test_a_pushed_bump_to_another_version_is_not_resumable(tmp_path):
    devkit, _, run = _a_devkit_with_origin(tmp_path)
    run("checkout", "--quiet", "-b", "release/v0.0.2", "origin/main")
    target = devkit / "scripts" / "new-project.py"
    target.write_text(f'{rel.FALLBACK_CONST} = "v0.0.3"\n', encoding="utf-8")
    run("commit", "-am", "Release v0.0.2")
    run("push", "--quiet", "origin", "release/v0.0.2")

    assert "does not set" in rel.unresumable(devkit, "v0.0.2", _git_run)


def test_release_pr_tells_no_pr_from_a_closed_one(monkeypatch):
    """`prepare_pr` resumes only when there was never a PR, so "none" and "closed" are
    two answers here, where `open_release_pr` collapses both to 0."""
    answers = iter([[], [{"number": 5, "state": "CLOSED"}], [{"number": 6, "state": "OPEN"}]])
    monkeypatch.setattr(rp, "_gh_json", lambda *_a: next(answers))

    assert rp.release_pr(Path("devkit"), "release/v0.0.2") == (0, "")
    assert rp.release_pr(Path("devkit"), "release/v0.0.2") == (5, "CLOSED")
    assert rp.open_release_pr(Path("devkit"), "release/v0.0.2") == 6


def test_release_pr_tells_a_gh_that_could_not_answer_from_no_pr(monkeypatch):
    """d428e8a4, 2026-12-18: #1114 had been open for seven hours when a `gh` that could
    not answer read as "no PR", and this PC cut release/v0.11.145 over it."""
    monkeypatch.setattr(rp, "_gh_json", lambda *_a: None)
    assert rp.release_pr(Path("devkit"), "release/v0.0.2") == (0, rp.UNKNOWN)
    assert rp.open_release_pr(Path("devkit"), "release/v0.0.2") == 0


def test_a_gh_that_cannot_name_the_pr_cuts_nothing_and_fails_nothing(monkeypatch):
    """Cutting the branch afresh is only right when there is no PR to reuse; unknown is
    not that, and the push over another run's branch is what d428e8a4 filed."""
    steps = _pr_stage(monkeypatch, rp.UNKNOWN, "")

    number, why = rp.prepare_pr(Path("devkit"), "v0.0.2")

    assert (number, steps) == (0, [])
    assert why.startswith(rp.NO_PR_ANSWER)
    assert rp.prepare_outcome(number, why) == 0


def _pr_stage(monkeypatch, state, why, never=True):
    """Drive `prepare_pr` with `gh` and git stubbed; return the steps it took.

    `never` is `never_had_a_pr`'s answer: False for a branch with a PR in its history,
    or for a `gh` that could not list it."""
    steps: list[str] = []
    monkeypatch.setattr(rp, "release_pr", lambda _d, _b: (7 if state else 0, state))
    monkeypatch.setattr(rp.release, "unresumable", lambda *_a: steps.append("ask") or why)
    monkeypatch.setattr(rp, "never_had_a_pr", lambda *_a: steps.append("history") or never)

    def prepare(*_a):
        steps.append("prepare")
        return True, "release/v0.0.2"

    def run(cmd, **_kw):
        steps.append(" ".join(cmd[:3]))
        return subprocess.CompletedProcess(cmd, 0, stdout="https://x/pull/42\n", stderr="")

    monkeypatch.setattr(rp.release, "prepare", prepare)
    monkeypatch.setattr(rp, "_run", run)
    return steps


def test_a_stranded_push_gets_its_pr_without_being_cut_again(monkeypatch):
    steps = _pr_stage(monkeypatch, "", "")

    assert rp.prepare_pr(Path("devkit"), "v0.0.2") == (42, "")
    assert steps == ["ask", "history", "gh pr create"]


def test_a_gh_that_cannot_list_the_history_is_not_read_as_no_history(monkeypatch):
    """An empty `gh pr view` answer is also what a failed `gh` returns, so a resumable
    branch is resumed only once `gh pr list --state all` says it never had a PR."""
    steps = _pr_stage(monkeypatch, "", "", never=False)

    rp.prepare_pr(Path("devkit"), "v0.0.2")

    assert steps == ["ask", "history", "prepare", "gh pr create"]
    assert rp.resume_refusal(Path("devkit"), "v0.0.2", "") == (
        "gh cannot show that it never had a PR"
    )


def test_never_had_a_pr_is_only_an_empty_answer(monkeypatch):
    """`[]` is the one "never"; a PR in the list, or no answer at all, is not."""
    asked: list[list[str]] = []
    answers = iter([[], [{"number": 7}], None])
    monkeypatch.setattr(rp, "_gh_json", lambda args, _cwd: asked.append(args) or next(answers))

    assert rp.never_had_a_pr(Path("devkit"), "release/v0.0.2")
    assert not rp.never_had_a_pr(Path("devkit"), "release/v0.0.2")
    assert not rp.never_had_a_pr(Path("devkit"), "release/v0.0.2")
    assert asked[0][:2] == ["pr", "list"]
    assert asked[0][asked[0].index("--state") + 1] == "all"


def test_a_failed_pr_create_is_reported_with_gh_s_words(monkeypatch):
    _pr_stage(monkeypatch, "", "")

    def refusing(cmd, **_kw):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="HTTP 502: bad gateway")

    monkeypatch.setattr(rp, "_run", refusing)

    assert rp.prepare_pr(Path("devkit"), "v0.0.2") == (
        0,
        "pushed release/v0.0.2 but the PR failed: HTTP 502: bad gateway",
    )


def test_a_branch_that_is_not_a_stranded_push_is_prepared(monkeypatch):
    steps = _pr_stage(monkeypatch, "", "not on origin")

    assert rp.prepare_pr(Path("devkit"), "v0.0.2") == (42, "")
    assert steps == ["ask", "prepare", "gh pr create"]


def test_a_closed_pr_is_never_resumed_behind_the_closers_back(monkeypatch):
    """Closing it was a decision; `prepare` then refuses the pushed branch out loud."""
    steps = _pr_stage(monkeypatch, "CLOSED", "")

    rp.prepare_pr(Path("devkit"), "v0.0.2")

    assert "ask" not in steps
    assert "prepare" in steps


def test_an_open_pr_is_reused_after_main_is_brought_into_it(monkeypatch):
    """#762, 2026-11-11: release/v0.11.86 was cut on 11-08 from a main whose Linux gate
    was red. The fix landed on main, but the reused PR still carried the old tree, so its
    gate stayed red and every run stopped on it, citing a red that main no longer had."""
    steps = _pr_stage(monkeypatch, "OPEN", "")

    assert rp.prepare_pr(Path("devkit"), "v0.0.2") == (7, "")
    assert steps == ["gh pr update-branch"]


def test_a_reused_pr_that_cannot_take_main_stops_the_release(monkeypatch):
    """Its gate would judge a tree that is not main's, so the release does not go on."""
    steps = _pr_stage(monkeypatch, "OPEN", "")

    def refuse(cmd, **_kw):
        steps.append(" ".join(cmd[:3]))
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="merge conflict")

    monkeypatch.setattr(rp, "_run", refuse)

    number, why = rp.prepare_pr(Path("devkit"), "v0.0.2")
    assert number == 0
    assert "#7" in why and "merge conflict" in why
    assert steps == ["gh pr update-branch"]


def test_an_open_pr_cut_from_green_is_reused_without_taking_main_in(monkeypatch):
    """Its tree is a commit whose gate passed plus the bump; main's tip may be red, and
    bringing it in is what would hand the release that red."""
    steps = _pr_stage(monkeypatch, "OPEN", "")
    monkeypatch.setattr(
        rp.release, "bring_up_to", lambda *a: steps.append(f"up to {a[2]}") or (True, "")
    )

    assert rp.prepare_pr(Path("devkit"), "v0.0.2", rp.release.GREEN) == (7, "")
    assert steps == [f"up to {rp.release.GREEN}"], "green, never main's update-branch"


def test_an_open_pr_cut_from_an_older_green_is_brought_up_to_today_s(monkeypatch):
    """#857, 2026-11-26..29: cut from a green whose pre-commit gate was red. The fix
    merged and green moved on, but every run reused #857 as it was, re-read its old red
    and stopped -- so no release carried `[delivery] e2e` and every consumer that set it
    failed `test_manifest_has_no_unknown_keys`."""
    asked: list[tuple] = []
    _pr_stage(monkeypatch, "OPEN", "")
    monkeypatch.setattr(
        rp.release,
        "bring_up_to",
        lambda *a: asked.append(a[1:3]) or (True, f"brought {a[1]} up to {a[2]}"),
    )

    assert rp.prepare_pr(Path("devkit"), "v0.0.2", rp.release.GREEN) == (7, "")
    assert asked == [("release/v0.0.2", rp.release.GREEN)]


def test_a_reused_green_pr_that_cannot_take_green_stops_the_release(monkeypatch):
    _pr_stage(monkeypatch, "OPEN", "")
    monkeypatch.setattr(rp.release, "bring_up_to", lambda *_a: (False, "merge conflict"))

    number, why = rp.prepare_pr(Path("devkit"), "v0.0.2", rp.release.GREEN)
    assert number == 0
    assert "#7" in why and "merge conflict" in why
    assert rp.reuse_green_pr(Path("devkit"), 7, "release/v0.0.2", rp.release.GREEN) == (
        0,
        f"could not bring #7 up to {rp.release.GREEN}: merge conflict",
    )


def test_a_new_release_branch_is_cut_from_the_base_it_is_given(monkeypatch):
    bases: list[str] = []
    _pr_stage(monkeypatch, "", "not on origin")
    monkeypatch.setattr(
        rp.release, "prepare", lambda *a: bases.append(a[-1]) or (True, "release/v0.0.2")
    )
    assert rp.prepare_pr(Path("devkit"), "v0.0.2", rp.release.GREEN) == (42, "")
    assert bases == [rp.release.GREEN]


def test_the_release_pr_merges_as_a_merge_commit_under_the_release_subject():
    """A squash would leave the tagged bump out of main's history, where the newest-tag
    test looks for it; the subject is what every reader of a release commit matches."""
    argv = rp.merge_argv(42, "v0.0.2")
    assert "merge_method=merge" in argv and "merge_method=squash" not in argv
    assert "commit_title=Release v0.0.2 (#42)" in argv
    assert rp.release.release_commit("m\x1fa b\x1fRelease v0.0.2 (#42)\n", "v0.0.2") == "b"


def test_the_tag_dispatch_names_the_commit_only_when_there_is_one():
    assert rp.tag_inputs("v0.0.2", "abc") == [
        "-f",
        "inputs[version]=v0.0.2",
        "-f",
        "inputs[phase]=tag",
        "-f",
        "inputs[commit]=abc",
    ]
    assert rp.tag_inputs("v0.0.2", "") == [
        "-f",
        "inputs[version]=v0.0.2",
        "-f",
        "inputs[phase]=tag",
    ]


def test_the_tag_is_dispatched_on_rest_with_its_branch_named(monkeypatch):
    """29a15417: `gh workflow run` with no `--ref` asked GraphQL for the default branch,
    whose quota was spent, so v0.11.160 merged and was not tagged."""
    calls: list[list[str]] = []
    newest = iter([7, 8])

    def run(cmd, *_a, **_kw):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(rp, "_run", run)
    monkeypatch.setattr(rp, "newest_workflow_run", lambda _devkit: next(newest))
    assert rp.dispatch_tag_workflow(Path("devkit"), "v0.0.2", "abc") == (8, "")
    [argv] = calls
    assert argv == rp.tag_dispatch_argv("v0.0.2", "abc")
    assert argv[:4] == ["gh", "api", "-X", "POST"]
    assert argv[4] == "repos/{owner}/{repo}/actions/workflows/release.yml/dispatches"
    assert "ref=main" in argv and "inputs[commit]=abc" in argv


def test_a_refused_tag_dispatch_is_returned_in_githubs_words(monkeypatch):
    monkeypatch.setattr(rp, "newest_workflow_run", lambda _devkit: 7)
    refused = subprocess.CompletedProcess([], 1, stdout="", stderr="HTTP 403: no\n")
    monkeypatch.setattr(rp, "_run", lambda *_a, **_kw: refused)
    assert rp.dispatch_tag_workflow(Path("devkit"), "v0.0.2") == (0, "HTTP 403: no")


def test_the_tag_commit_is_read_off_main_after_a_fetch(monkeypatch):
    calls: list[list[str]] = []

    def run(cmd, *_a, **_kw):
        calls.append(list(cmd))
        out = "m\x1fmain1 bump1\x1fRelease v1.0.0 (#5)\n" if "log" in cmd else ""
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    monkeypatch.setattr(rp, "_run", run)
    assert rp.release_tag_commit(Path("devkit"), "v1.0.0") == "bump1"
    assert "fetch" in calls[0] and rp.release.MAIN in calls[1]
    assert rp.release_tag_commit(Path("devkit"), "v9.9.9") == "", "main's tip, as before"


REJECTED = "`git push -u origin release/v0.0.2`: ! [remote rejected] (reference already exists)"


def _rejected_push(monkeypatch, why, on_origin):
    """`_pr_stage` with `prepare` refused at its push, and origin holding the branch
    afterwards exactly when `on_origin` says so."""
    steps = _pr_stage(monkeypatch, "", why)
    monkeypatch.setattr(
        rp.release, "prepare", lambda *_a: steps.append("prepare") or (False, REJECTED)
    )
    monkeypatch.setattr(
        rp.release, "pushed_to_origin", lambda *_a: steps.append("ls-remote") or on_origin
    )
    return steps


def test_a_push_lost_to_a_concurrent_run_yields_the_release_to_it(monkeypatch):
    """2026-10-11: two runs cut release/v0.11.58 seconds apart. The winner opened #619 and
    shipped it; the loser's push was rejected and it filed a failure for a release that
    went out. Origin not holding the branch before the prepare, and holding it after, is
    another run's push -- so this one stands down rather than fail or drive that PR too."""
    steps = _rejected_push(monkeypatch, rp.release.NOT_ON_ORIGIN, True)

    number, why = rp.prepare_pr(Path("devkit"), "v0.0.2")

    assert number == rp.ANOTHER_RUN
    assert "another run pushed release/v0.0.2" in why
    assert steps == ["ask", "prepare", "ls-remote"]


@pytest.mark.parametrize(
    ("why", "on_origin"),
    [
        (rp.release.NOT_ON_ORIGIN, False),  # the push failed and nobody else's landed
        (rp.release.NOT_ON_ORIGIN, None),  # origin could not be asked: not a yes
        ("release/v0.0.2's commit is not `Release v0.0.2`", True),  # there before: foreign
    ],
)
def test_any_other_failed_prepare_stays_a_failure(monkeypatch, why, on_origin):
    _rejected_push(monkeypatch, why, on_origin)

    assert rp.prepare_pr(Path("devkit"), "v0.0.2") == (0, f"prepare failed: {REJECTED}")


def test_lost_the_push_race_asks_origin_only_about_a_branch_it_did_not_hold(monkeypatch):
    asked: list[str] = []
    monkeypatch.setattr(rp.release, "pushed_to_origin", lambda _d, b, _r: asked.append(b) or True)
    monkeypatch.setattr(rp, "release_pr", lambda _d, _b: (0, ""))

    assert rp.lost_the_push_race(Path("devkit"), "v0.0.2", rp.release.NOT_ON_ORIGIN, REJECTED)
    assert not rp.lost_the_push_race(Path("devkit"), "v0.0.2", "its PR is CLOSED", REJECTED)
    assert asked == ["release/v0.0.2"]


def test_a_branch_refused_mid_race_yields_once_the_other_run_opens_its_pr(monkeypatch):
    """3a78acfa, 2026-12-01: the laptop pushed release/v0.11.113 seconds before this PC
    asked about it, so the branch was on origin with no PR yet and `resume_refusal`
    refused it; this run's push was rejected while the laptop's #947 shipped the
    release. A PR open after the failed prepare, when none was open before, is that
    other run's, so this one stands down instead of filing a failure."""
    steps = _rejected_push(monkeypatch, "gh cannot show that it never had a PR", True)
    answers = iter([(0, ""), (947, "OPEN")])  # before the prepare, then after it
    monkeypatch.setattr(rp, "release_pr", lambda _d, _b: next(answers))

    number, why = rp.prepare_pr(Path("devkit"), "v0.0.2")

    assert number == rp.ANOTHER_RUN
    assert "another run pushed release/v0.0.2" in why
    assert "ls-remote" not in steps, "an open PR answers it; origin need not be asked"


def test_lost_the_push_race_reads_a_pr_open_now_as_another_runs(monkeypatch):
    monkeypatch.setattr(rp, "release_pr", lambda _d, _b: (947, "OPEN"))
    assert rp.lost_the_push_race(Path("devkit"), "v0.0.2", "its PR is CLOSED", REJECTED)
    monkeypatch.setattr(rp, "release_pr", lambda _d, _b: (946, "CLOSED"))
    assert not rp.lost_the_push_race(Path("devkit"), "v0.0.2", "its PR is CLOSED", REJECTED)


NO_HISTORY = "gh cannot show that it never had a PR"


def test_a_rejected_push_yields_to_a_plain_bump_though_gh_names_no_pr(monkeypatch):
    """d4b76da0, 2026-12-16: #1087 was eight seconds old when this PC's push of
    release/v0.11.138 was rejected, `gh` still named no PR, and a failure was filed for a
    release that went out. Origin holding exactly the bump is the other run's push."""
    _rejected_push(monkeypatch, NO_HISTORY, True)
    answers = iter([NO_HISTORY, ""])  # `unresumable` before the prepare, then after it
    monkeypatch.setattr(rp.release, "unresumable", lambda *_a: next(answers))

    number, why = rp.prepare_pr(Path("devkit"), "v0.0.2")

    assert number == rp.ANOTHER_RUN
    assert "another run pushed release/v0.0.2" in why


@pytest.mark.parametrize(
    ("refusal", "failure", "unresumable"),
    [
        ("its PR is CLOSED", REJECTED, ""),  # closing it was somebody's decision
        (NO_HISTORY, "`git commit`: a hook failed", ""),  # nothing was rejected
        (NO_HISTORY, REJECTED, "release/v0.0.2 is 2 commit(s) ahead"),  # not a bump
    ],
)
def test_with_no_pr_named_anything_but_a_rejected_bump_stays_a_failure(
    monkeypatch, refusal, failure, unresumable
):
    monkeypatch.setattr(rp, "release_pr", lambda _d, _b: (0, ""))
    monkeypatch.setattr(rp.release, "unresumable", lambda *_a: unresumable)
    assert not rp.lost_the_push_race(Path("devkit"), "v0.0.2", refusal, failure)


def _two_pcs(root):
    """Two checkouts of one bare origin, as two machines cutting one release."""
    origin = root / "origin.git"
    made = [["git", "init", "-q", "--bare", str(origin)]]
    for name in ("pc-a", "pc-b"):
        made.append(["git", "init", "-q", str(root / name)])
        made.append(["git", "-C", str(root / name), "remote", "add", "origin", str(origin)])
    for command in made:
        subprocess.run(command, capture_output=True, text=True, check=True)
    return root / "pc-a", root / "pc-b"


def test_only_one_pc_cuts_a_version(tmp_path, capsys):
    """Both PCs' fix passes start the pipeline off one `green` within seconds; the second
    never reaches the push, and its job does not fail."""
    a, b = _two_pcs(tmp_path)
    ran: list[str] = []

    def cut_on_b() -> int:
        ran.append("b")
        return 0

    def cut_on_a() -> int:
        ran.append("a")
        assert rp.claimed(b, "v0.0.2", "pc-b", cut_on_b) == 0
        return 0

    assert rp.claimed(a, "v0.0.2", "pc-a", cut_on_a) == 0
    assert ran == ["a"]
    assert "pc-a is already cutting v0.0.2" in capsys.readouterr().out
    assert rp.claimed(b, "v0.0.3", "pc-b", cut_on_b) == 0
    assert ran == ["a", "b"], "another version is another claim"


def test_a_release_that_failed_gives_its_claim_back(tmp_path):
    a, b = _two_pcs(tmp_path)
    assert rp.claimed(a, "v0.0.2", "pc-a", lambda: 2) == 2

    def dies() -> int:
        raise OSError("boom")

    with pytest.raises(OSError, match="boom"):
        rp.claimed(a, "v0.0.2", "pc-a", dies)
    assert rp.claimed(b, "v0.0.2", "pc-b", lambda: 1) == 1, "pc-b had its turn"


def test_the_fix_pass_reads_a_run_as_alive_only_while_it_holds_its_claim(tmp_path):
    """c7bfb3c9: the pass waited on a release PR whose run had died. It reads the run off
    `release_claim_id`'s claim, which a live run holds and a failed one gives back."""
    fix_release = load_script("scripts/fix_release.py")
    a, b = _two_pcs(tmp_path)
    assert rp.release_claim_id("v0.0.2") == "release-v0.0.2"
    now = _dt.datetime.now(_dt.UTC)
    assert not fix_release.release_run_alive(b, "v0.0.2", now), "no run, no claim"
    seen = []

    def cut() -> int:
        seen.append(fix_release.release_run_alive(b, "v0.0.2", now))
        return 2

    assert rp.claimed(a, "v0.0.2", "pc-a", cut) == 2
    assert seen == [True], "pc-b sees pc-a's run while it runs"
    assert not fix_release.release_run_alive(b, "v0.0.2", now), "the failed run gave it back"


def test_a_claim_that_cannot_be_made_does_not_hold_the_release(tmp_path, capsys):
    a, _ = _two_pcs(tmp_path)
    gone = str(tmp_path / "gone.git")
    subprocess.run(["git", "-C", str(a), "remote", "set-url", "origin", gone], check=True)
    assert rp.claimed(a, "v0.0.2", "pc-a", lambda: 0) == 0
    assert "could not claim v0.0.2" in capsys.readouterr().out


def test_main_cuts_a_release_only_through_its_claim():
    assert "return claimed(" in inspect.getsource(rp.main)


def test_a_release_pr_names_the_machine_and_job_that_started_it():
    """2026-10-11: #619 was opened by a run whose record stayed on another machine, and
    the nightly job here that lost the race to it could not say who that was."""
    env = {rp.JOB_ENV: "Scheduled: Devkit Release", rp.harness_events.HOST_ENV: "laptop"}
    origin = rp.started_by(env)
    assert origin == "Started on `laptop` by the `Scheduled: Devkit Release` job."
    body = rp.PR_BODY.format(version="v0.0.2", expected=rp.EXPECTED_RED_TEST, origin=origin)
    assert origin in body


def test_a_release_no_wrapper_named_says_it_was_started_by_hand():
    origin = rp.started_by({rp.JOB_ENV: "  ", rp.harness_events.HOST_ENV: "laptop"})
    assert origin.startswith("Started on `laptop` by hand")


def test_the_job_variable_is_the_one_log_wrap_sets():
    assert rp.JOB_ENV == load_script("scripts/log-wrap.py").JOB_ENV


def test_a_yielded_release_exits_clean_and_a_failed_one_does_not(capsys):
    assert rp.prepare_outcome(rp.ANOTHER_RUN, "another run pushed release/v0.0.2") == 0
    said = capsys.readouterr().out
    assert "that run carries the release" in said
    assert "its PR says which machine and job started it" in said
    assert rp.prepare_outcome(0, "prepare failed: boom") == 2
    assert "prepare failed: boom" in capsys.readouterr().err


def test_a_release_step_github_or_the_network_failed_is_retried_not_filed(capsys):
    """019cb486: the push of green into the release branch timed out after 300 s and the
    job exited 2, filing a harness defect no fixer could change."""
    timed_out = (
        "could not bring #1114 up to origin/green: `git push` of origin/green into "
        "release/v0.11.145: fatal: unable to access 'https://github.com/o/devkit.git/': "
        "Connection timed out after 300017 milliseconds"
    )
    assert rp.prepare_outcome(0, timed_out) == 0
    said = capsys.readouterr()
    assert "next pass tries again" in said.out and said.err == ""
    assert rp.prepare_outcome(0, "prepare failed: release/v0.0.2 was closed") == 2


def test_the_pipeline_exits_through_prepare_outcome():
    """`run_pipeline` reads no PR to drive -- a failure or a yield -- through
    `prepare_outcome`, so a yield is never mistaken for PR number -1. The read moved into
    `prepare_and_merge` (#869), whose ending `run_pipeline` returns unchanged."""
    assert "return prepare_outcome(number, failure)" in inspect.getsource(rp.prepare_and_merge)
    assert "(ended := prepare_and_merge(" in inspect.getsource(rp.run_pipeline)


def _git_run(cmd, env=None):
    """Stands in for `release-pipeline.py`'s `_run`, which is what `prepare` spawns
    through in production -- the same call without its console-discipline flags."""
    return subprocess.run(list(cmd), capture_output=True, text=True, check=False, env=env)


def _a_devkit_with_origin(root):
    """A checkout with a real `origin` and a bumpable `scripts/new-project.py`.

    Returns `(devkit, origin, run)`. `origin` is a bare repo on disk, so pointing the
    remote at a path that does not exist is how a test makes the network fail.
    """
    origin = root / "origin.git"
    subprocess.run(
        ["git", "init", "--quiet", "--bare", "--initial-branch", "main", str(origin)],
        capture_output=True,
        text=True,
        check=True,
    )

    devkit = root / "devkit"
    (devkit / "scripts").mkdir(parents=True)
    run = _a_repo(devkit)
    run("remote", "add", "origin", str(origin))
    target = devkit / "scripts" / "new-project.py"
    target.write_text(f'{rel.FALLBACK_CONST} = "v0.0.1"\n', encoding="utf-8")
    run("add", "-A")
    run("commit", "-m", "initial")
    run("push", "--quiet", "-u", "origin", "HEAD:main")
    run("fetch", "--quiet", "origin")
    return devkit, origin, run


def _a_repo(root):
    """A real repository, because `changed_since_tag` resolves the default branch and
    then diffs against a remote-tracking ref -- two behaviours a fake `git` would only
    restate."""

    def run(*args):
        return subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            check=True,
        )

    run("init", "--quiet")
    run("config", "user.email", "test@example.com")
    run("config", "user.name", "Test")
    run("config", "commit.gpgsign", "false")
    # `install-git-policy.py` sets `core.hooksPath` *globally*, so on a developer's own
    # machine the branch policy reaches into a throwaway repo under `tmp_path` and
    # refuses the first commit -- its branch is `master`, which is protected. Point the
    # path at an empty directory so these tests answer the same on a machine with the
    # policy installed and one without.
    empty = root / ".git" / "no-hooks"
    empty.mkdir(parents=True, exist_ok=True)
    run("config", "core.hooksPath", str(empty))
    return run
