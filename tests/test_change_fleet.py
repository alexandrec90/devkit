"""`scripts/change_fleet.py`: every PC's trail of changes, sent and joined into one."""

from __future__ import annotations

import base64
import datetime as _dt
import sys
import zlib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import change_fleet  # noqa: E402 - after the sys.path insert, as every script test
import change_log  # noqa: E402 - after the sys.path insert, as every script test
from change_log import FAILED, NA, PASSED, PENDING, REPORTED  # noqa: E402 - as above

NOW = _dt.datetime(2026, 12, 25, 12, 0, tzinfo=_dt.UTC)
EARLY, LATE = "2026-12-24T01:00:00+00:00", "2026-12-24T05:00:00+00:00"


def verdict(status: str, at: str = EARLY, **more) -> dict:
    return {"status": status, "sha": "a" * 40, "at": at, "detail": status, "history": [], **more}


def rec(key: str = "#1", **fields) -> dict:
    base = {"key": key, "title": "t", "state": change_log.MERGED, "kind": change_log.CHANGE}
    return {**base, "merged": EARLY, "stages": {}, **fields}


def log(*records: dict, project: str = "tv", fetched: str = EARLY, **tiers: bool) -> dict:
    return {
        **change_log.empty(project),
        "fetched": fetched,
        "tiers": tiers,
        "records": {r["key"]: r for r in records},
    }


def test_a_deploy_and_qa_run_on_another_pc_are_shown_not_grey(tmp_path):
    """The page's PC ran neither, and showed both as no result (2026-12-25)."""
    change_log.save(log(rec(), ci=True, deploy=False, qa=False), tmp_path / "here")
    ran = rec(stages={"deploy": verdict(PASSED), "qa": verdict(PASSED)})
    change_log.save(log(ran, deploy=True, qa=True), tmp_path / "there")
    change_log.save(log(rec("#7"), project="elsewhere"), tmp_path / "there")
    trails = {"pc-b": change_fleet.packed(tmp_path / "there")}
    seen = change_fleet.view(tmp_path / "here", NOW, trails)
    assert [p["project"] for p in seen["projects"]] == ["elsewhere", "tv"]
    stages = next(c for c in seen["changes"] if c["project"] == "tv")["stages"]
    assert (stages["deploy"]["label"], stages["qa"]["label"]) == ("deployed", "passed")
    assert stages["ci"]["label"] == "pending" and seen["missing"] == []


def test_a_pc_that_sent_no_trail_is_named_and_the_rest_still_shown(tmp_path):
    change_log.save(log(rec()), tmp_path)
    broken = base64.b64encode(zlib.compress(b"{}")).decode()
    trails = {"pc-b": None, "pc-c": "not packed", "pc-d": broken}
    seen = change_fleet.view(tmp_path, NOW, trails)
    assert seen["missing"] == ["pc-b", "pc-c", "pc-d"] and len(seen["changes"]) == 1


def test_a_packed_trail_reads_back_with_its_bodies_cut_where_the_page_marks_them(tmp_path):
    change_log.save(log(rec(body="x" * 9000), rec("#2", body=None)), tmp_path)
    [back] = change_fleet.unpacked(change_fleet.packed(tmp_path)) or []
    assert len(back["records"]["#1"]["body"]) == change_log.BODY_SHOWN + 1
    assert back["records"]["#2"]["body"] == ""


@pytest.mark.parametrize(
    ("ours", "theirs", "want"),
    [
        (verdict(FAILED, LATE), verdict(PASSED, EARLY), PASSED),
        (verdict(PASSED), verdict(FAILED), PASSED),
        (verdict(NA), verdict(FAILED), FAILED),
        (verdict(REPORTED, LATE), verdict(PASSED, EARLY), REPORTED),
        (verdict(REPORTED, EARLY), verdict(PASSED, LATE), PASSED),
        (verdict(REPORTED), verdict(FAILED), REPORTED),
    ],
)
def test_which_of_two_pcs_verdicts_stands(ours, theirs, want):
    assert change_fleet.better(ours, theirs)["status"] == want
    assert change_fleet.better(theirs, ours)["status"] == want


def test_a_red_another_pc_later_turned_green_stays_in_the_history():
    won = change_fleet.better(verdict(FAILED, EARLY), verdict(PASSED, LATE))
    assert [past["status"] for past in won["history"]] == [FAILED]
    # A red run after the green never judged this change broken: the green contains it.
    assert change_fleet.better(verdict(FAILED, LATE), verdict(PASSED, EARLY))["history"] == []


def test_the_pc_read_last_decides_and_the_other_fills_what_it_lacks():
    stale = rec(state=change_log.OPEN, follows="#9", link_why="why", qa_note="a QA session is on")
    fresh = rec(qa_note="before robo QA started here", acked={"at": EARLY, "why": "old"})
    stale["acked"] = {"at": LATE, "why": "new"}
    logs = [log(stale, fetched=EARLY, qa=True), log(fresh, fetched=LATE, ci=True)]
    [whole] = change_fleet.joined(logs)
    one = whole["records"]["#1"]
    assert one["state"] == change_log.MERGED and one["follows"] == "#9"
    assert one["qa_note"].startswith("a QA session") and one["acked"]["why"] == "new"
    assert whole["tiers"] == {"ci": True, "qa": True}
    assert fresh["qa_note"].startswith("before"), "the logs handed in are not changed"


def test_a_stage_no_pc_has_judged_yet_is_pending_once_any_pc_runs_it():
    [whole] = change_fleet.joined([log(rec(), e2e=False), log(rec(), e2e=True)])
    assert change_log.stage_status(whole, rec(), "e2e")["status"] == PENDING
