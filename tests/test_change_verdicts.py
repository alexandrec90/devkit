"""`scripts/change_verdicts.py`: what each stage said of each change, kept as a trail."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import change_log  # noqa: E402 - after the sys.path insert, as every script test
import change_verdicts as cv  # noqa: E402 - after the sys.path insert, as every script test
import deploy_merged  # noqa: E402 - after the sys.path insert, as every script test
import e2e_results  # noqa: E402 - after the sys.path insert, as every script test
import qa_state  # noqa: E402 - after the sys.path insert, as every script test

SHA = {n: str(n) * 40 for n in range(1, 8)}
PLACE = {SHA[n]: n for n in SHA}


def rec(n: int, kind: str = change_log.CHANGE, **fields) -> dict:
    return {
        "key": f"#{n}",
        "number": n,
        "title": f"pr {n}",
        "state": change_log.MERGED,
        "kind": kind,
        "sha": SHA[n],
        "stages": {},
        **fields,
    }


def log_of(*records: dict) -> dict:
    log = change_log.empty("tv")
    log["records"] = {r["key"]: r for r in records}
    return log


def ci(n: int, status: str, detail: str = "") -> cv.Verdict:
    return cv.Verdict("ci", SHA[n], status, f"2026-12-13T{n:02d}:00:00Z", detail)


def status(log: dict, n: int, stage: str = "ci") -> str | None:
    return (log["records"][f"#{n}"]["stages"].get(stage) or {}).get("status")


# --- apply ------------------------------------------------------------------------------------------


def test_a_green_is_true_of_every_pr_its_commit_contains_and_no_later_one():
    log = log_of(rec(1), rec(2), rec(3))
    cv.apply(log, PLACE, [ci(2, change_log.PASSED)])
    assert [status(log, n) for n in (1, 2, 3)] == ["passed", "passed", None]
    assert log["through"]["ci"] == SHA[2]


def test_a_red_blames_only_the_prs_merged_since_the_stages_last_verdict():
    log = log_of(rec(1), rec(2), rec(3), rec(4))
    cv.apply(log, PLACE, [ci(2, change_log.FAILED, "lint")])
    assert [status(log, n) for n in (1, 2)] == [change_log.NA, change_log.NA], "before the trail"
    assert "not blamed" in log["records"]["#1"]["stages"]["ci"]["detail"]
    cv.apply(log, PLACE, [ci(4, change_log.FAILED, "lint")])
    assert [status(log, n) for n in (3, 4)] == ["failed", "failed"]
    cv.apply(log, PLACE, [ci(4, change_log.PASSED)])
    assert status(log, 1) == "passed", "a green replaces the not-blamed note"
    assert log["records"]["#1"]["stages"]["ci"]["history"][0]["status"] == change_log.NA


def test_a_red_turned_green_keeps_its_red_and_hangs_the_fix_off_the_red_change():
    log = log_of(rec(1), rec(2), rec(3, change_log.FIX, title="Fix lint"))
    cv.apply(log, PLACE, [ci(1, change_log.PASSED), ci(2, change_log.FAILED, "lint: E501")])
    cv.apply(log, PLACE, [ci(3, change_log.PASSED)])
    stage = log["records"]["#2"]["stages"]["ci"]
    assert stage["status"] == "passed" and stage["fixed_by"] == "#3"
    assert stage["history"] == [
        {"status": "failed", "sha": SHA[2], "at": "2026-12-13T02:00:00Z", "detail": "lint: E501"}
    ]
    fix = log["records"]["#3"]
    assert fix["follows"] == "#2" and fix["link_why"] == "CI red at 222222222: lint: E501"
    assert status(log, 3) == "passed"


def test_a_red_that_went_green_with_no_fix_between_is_said_to_have():
    log = log_of(rec(1), rec(2))
    cv.apply(log, PLACE, [ci(1, change_log.PASSED), ci(2, change_log.FAILED)])
    cv.apply(log, PLACE, [cv.Verdict("ci", SHA[2], change_log.PASSED, "2026-12-13T09:00:00Z")])
    assert log["records"]["#2"]["stages"]["ci"]["status"] == "failed", "same commit: no newer green"
    log["records"]["#3"] = rec(3)
    cv.apply(log, PLACE, [ci(3, change_log.PASSED)])
    assert log["records"]["#2"]["stages"]["ci"]["fixed_by"] == ""


def test_a_later_red_never_overwrites_a_pr_that_passed():
    log = log_of(rec(1), rec(2))
    cv.apply(log, PLACE, [ci(1, change_log.PASSED), ci(2, change_log.FAILED)])
    assert status(log, 1) == "passed" and status(log, 2) == "failed"


def test_a_verdict_at_a_commit_off_the_branch_counts_for_nothing():
    log = log_of(rec(1))
    cv.apply(log, PLACE, [cv.Verdict("ci", "f" * 40, change_log.PASSED, "x")])
    assert status(log, 1) is None and "ci" not in log["through"]


def test_the_fixer_is_one_in_the_red_changes_chain_before_any_other_fix():
    records = {r["key"]: r for r in (rec(1), rec(2, change_log.FIX), rec(3, follows="#1"), rec(4))}
    assert cv.fixer(records, PLACE, records["#1"], (1, 4))["key"] == "#3"
    assert cv.fixer(records, PLACE, records["#4"], (3, 4)) is None
    assert cv.fixer(records, PLACE, records["#4"], (1, 4))["key"] == "#2"


def test_record_verdict_ignores_a_red_after_a_verdict_and_a_green_on_a_green():
    records = {"#1": rec(1)}
    cv.record_verdict(records, records["#1"], ci(1, change_log.PASSED), PLACE)
    cv.record_verdict(records, records["#1"], ci(2, change_log.FAILED), PLACE)
    cv.record_verdict(records, records["#1"], ci(3, change_log.PASSED), PLACE)
    assert records["#1"]["stages"]["ci"]["sha"] == SHA[1]


# --- reading verdicts --------------------------------------------------------------------------------


def test_ci_verdicts_are_the_gates_judging_runs():
    runs = [
        {
            "headSha": SHA[3],
            "status": "in_progress",
            "conclusion": "",
            "url": "u3",
            "createdAt": "t3",
        },
        {
            "headSha": SHA[2],
            "status": "completed",
            "conclusion": "cancelled",
            "url": "u2",
            "createdAt": "t2",
        },
        {
            "headSha": SHA[1],
            "status": "completed",
            "conclusion": "failure",
            "url": "u1",
            "createdAt": "t1",
        },
        {
            "headSha": SHA[4],
            "status": "completed",
            "conclusion": "success",
            "url": "u4",
            "createdAt": "t4",
        },
    ]

    def gh(*_args, **_kw):
        return subprocess.CompletedProcess([], 0, json.dumps(runs), "")

    assert cv.ci_verdicts(gh, "main") == [
        cv.Verdict("ci", SHA[1], "failed", "t1", "failure: u1"),
        cv.Verdict("ci", SHA[4], "passed", "t4", "u4"),
    ]


def test_tier_verdicts_read_this_pcs_results_and_say_which_stages_have_any(tmp_path):
    write = e2e_results.write
    write(e2e_results.Result("tv", "passed", sha=SHA[1], finished="f1"), tmp_path, e2e_results.E2E)
    red = e2e_results.Result("tv", "failed", sha=SHA[2], finished="f2", signature=("a::b", "c::d"))
    write(red, tmp_path, e2e_results.MEDIUM)
    write(
        e2e_results.Result("tv", "skipped", sha=SHA[2], reason="no stack"),
        tmp_path,
        e2e_results.HEALTH,
    )
    found, has = cv.tier_verdicts("tv", tmp_path)
    assert [(v.stage, v.status, v.detail) for v in found] == [
        ("e2e", "passed", ""),
        ("medium", "failed", "a::b c::d"),
    ]
    assert has == {"e2e": True, "medium": True, "health": True, "deploy": False}
    deploy_merged.write(deploy_merged.Deployed("tv", SHA[2], "passed", "f3"), "", tmp_path)
    found, has = cv.tier_verdicts("tv", tmp_path)
    assert found[-1] == cv.Verdict("deploy", SHA[2], "passed", "f3", "") and has["deploy"]


# --- robo QA -----------------------------------------------------------------------------------------


def qa(**fields) -> qa_state.State:
    return qa_state.State(**fields)


def test_each_qa_round_is_put_on_the_prs_it_named_and_a_report_on_its_batch():
    log = log_of(rec(1), rec(2), rec(3, change_log.QA_FIX), rec(4))
    state = qa(
        history=[
            {"result": "fail", "prs": [1, 2], "target": SHA[2], "at": "a1", "why": "5 LU apart"},
            {"result": "pass", "prs": [1, 2], "target": SHA[3], "at": "a2", "why": "1 LU apart"},
            {"result": "fail", "prs": [4], "target": SHA[4], "at": "a3", "why": "no"},
        ],
        reports=[{"at": "a4", "why": "QA failed 2 rounds", "prs": [{"number": 4}]}],
    )
    cv.apply_qa_rounds(log["records"], state, PLACE)
    stage = log["records"]["#1"]["stages"]["qa"]
    assert stage["status"] == "passed" and stage["fixed_by"] == "#3"
    assert stage["history"][0]["detail"] == "5 LU apart"
    assert log["records"]["#4"]["stages"]["qa"]["status"] == change_log.REPORTED


def test_a_pr_with_no_qa_round_is_told_where_it_stands():
    state = qa(qa_through=SHA[3], status=qa_state.QA, prs=[{"number": 5}], why="")
    marks = (2, 3)
    assert cv.qa_note(state, rec(1), 1, marks) == "before robo QA started here"
    assert cv.qa_note(state, rec(3), 3, marks).startswith("before robo QA's records")
    assert cv.qa_note(state, rec(5), 5, marks) == "a QA session is checking it now"
    fixing = qa(status=qa_state.FIXING, prs=[{"number": 5}], why="4 LU apart")
    assert cv.qa_note(fixing, rec(5), 5, marks).endswith("4 LU apart")
    assert cv.qa_note(qa(), rec(6), 6, marks) == "waits for every tier to pass, then QA"


def test_apply_qa_notes_every_pr_without_a_round_and_none_with_one():
    log = log_of(rec(1), rec(2), rec(4))
    log["qa_start"] = SHA[1]
    state = qa(
        qa_through=SHA[2], history=[{"result": "pass", "prs": [2], "target": SHA[2], "at": "a"}]
    )
    cv.apply_qa(log, state, PLACE)
    records = log["records"]
    assert records["#1"]["qa_note"] == "before robo QA started here"
    assert "qa_note" not in records["#2"] and records["#2"]["stages"]["qa"]["status"] == "passed"
    assert records["#4"]["qa_note"] == "waits for every tier to pass, then QA"
