"""`scripts/change_log.py`: the change trail's file, its chains, flags and the page's view."""

from __future__ import annotations

import datetime as _dt
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import change_log  # noqa: E402 - after the sys.path insert, as every script test

NOW = _dt.datetime(2026, 12, 14, 12, 0, tzinfo=_dt.UTC)


def rec(key: str, **fields) -> dict:
    base = {
        "key": key,
        "title": f"title {key}",
        "state": change_log.MERGED,
        "kind": change_log.CHANGE,
        "merged": "2026-12-13T10:00:00+00:00",
        "stages": {},
    }
    return {**base, **fields}


def log_of(*records: dict, tiers: dict | None = None) -> dict:
    log = change_log.empty("tv")
    log["records"] = {r["key"]: r for r in records}
    log["tiers"] = tiers or {}
    return log


def passed(sha: str = "a" * 40, at: str = "2026-12-13T11:00:00+00:00") -> dict:
    return {"status": change_log.PASSED, "sha": sha, "at": at, "detail": "", "history": []}


def failed(at: str, detail: str = "boom") -> dict:
    return {"status": change_log.FAILED, "sha": "b" * 40, "at": at, "detail": detail, "history": []}


# --- the file ------------------------------------------------------------------------------------


def test_a_log_saves_and_loads_back_and_a_broken_one_reads_as_empty(tmp_path):
    assert change_log.load("tv", tmp_path) == change_log.empty("tv")
    log = log_of(rec("#1"))
    path = change_log.save(log, tmp_path)
    assert path == change_log.path_for("tv", tmp_path)
    assert change_log.load("tv", tmp_path) == log
    assert change_log.projects(tmp_path) == ["tv"]
    for text in ("not json", "[]", '{"records": []}'):
        path.write_text(text, encoding="utf-8")
        assert change_log.load("tv", tmp_path) == change_log.empty("tv")


def test_an_older_log_gains_every_key_a_newer_one_has(tmp_path):
    path = change_log.path_for("tv", tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text('{"project": "tv", "records": {}}', encoding="utf-8")
    assert set(change_log.load("tv", tmp_path)) == set(change_log.empty("tv"))


def test_parse_time_reads_utc_naive_and_offset_stamps_and_refuses_the_rest():
    assert change_log.parse_time("2026-12-13T10:00:00Z") == _dt.datetime(
        2026, 12, 13, 10, tzinfo=_dt.UTC
    )
    assert change_log.parse_time("2026-12-13T10:00:00").tzinfo is not None
    assert change_log.parse_time("2026-12-13T05:00:00-05:00") == _dt.datetime(
        2026, 12, 13, 10, tzinfo=_dt.UTC
    )
    assert change_log.parse_time("") is None and change_log.parse_time("soon") is None


# --- chains --------------------------------------------------------------------------------------


def test_a_chain_is_its_root_and_every_record_that_follows_it_oldest_first():
    records = {
        "#1": rec("#1", merged="2026-12-10T00:00:00Z"),
        "#3": rec("#3", follows="#2", merged="2026-12-12T00:00:00Z"),
        "#2": rec("#2", follows="#1", merged="2026-12-11T00:00:00Z"),
        "#9": rec("#9"),
    }
    assert change_log.root_of(records, "#3") == "#1"
    found = change_log.chains(records)
    assert [r["key"] for r in found["#1"]] == ["#1", "#2", "#3"]
    assert [r["key"] for r in found["#9"]] == ["#9"]


def test_a_loop_of_follows_names_no_root_and_a_missing_target_ends_the_walk():
    records = {
        "#1": rec("#1", follows="#2"),
        "#2": rec("#2", follows="#1"),
        "#3": rec("#3", follows="#7"),
    }
    assert change_log.root_of(records, "#1") == "#1"
    assert change_log.root_of(records, "#3") == "#3"


# --- stages ---------------------------------------------------------------------------------------


def test_a_stage_with_no_verdict_is_pending_only_where_it_applies():
    log = log_of(tiers={"ci": True, "e2e": False})
    record = rec("#1", stages={"medium": passed()})
    assert change_log.stage_status(log, record, "medium")["status"] == change_log.PASSED
    assert change_log.stage_status(log, record, "ci")["status"] == change_log.PENDING
    assert change_log.stage_status(log, record, "e2e")["status"] == change_log.NA
    closed = rec("#2", state=change_log.CLOSED)
    assert change_log.stage_status(log, closed, "ci")["status"] == change_log.NA
    tidy = rec("#3", kind=change_log.BOOKKEEPING)
    assert change_log.stage_status(log, tidy, "qa")["status"] == change_log.NA


def test_robo_qas_note_says_where_a_pr_with_no_round_stands():
    log = log_of(tiers={"qa": True})
    before = rec("#1", qa_note="before robo QA started here")
    waiting = rec("#2", qa_note="waits for every tier to pass, then QA")
    assert change_log.stage_status(log, before, "qa")["status"] == change_log.NA
    assert change_log.stage_status(log, waiting, "qa") == {
        "status": change_log.PENDING,
        "label": "pending",
        "detail": "waits for every tier to pass, then QA",
    }
    for note, label in (
        ("a QA session is checking it now", "running"),
        ("QA failed; its fix is in the tiers: x", "being fixed"),
        ("before robo QA started here", "not tracked"),
    ):
        assert change_log.stage_status(log, rec("#3", qa_note=note), "qa")["label"] == label


def test_every_result_says_what_happened_and_never_its_columns_name():
    """The owner, 2026-12-25: every cell of a column repeated the column's name."""
    log = log_of(tiers=dict.fromkeys(change_log.STAGES, True))
    reported = {**passed(), "status": change_log.REPORTED}
    untracked = {**passed(), "status": change_log.NA}
    for stage in change_log.STAGES:
        done = "deployed" if stage == "deploy" else "passed"
        for seen, label in (
            (passed(), done),
            (failed("x"), "failed"),
            (reported, "failed twice"),
            (untracked, "not tracked"),
            (None, "pending"),
        ):
            record = rec("#1", stages={stage: seen} if seen else {})
            assert change_log.stage_status(log, record, stage)["label"] == label
        none = change_log.stage_status(log_of(), rec("#1"), stage)
        assert none["label"] in {"not set up", "nothing to install", "not started"}
        closed = change_log.stage_status(log, rec("#1", state=change_log.CLOSED), stage)
        assert closed["label"] == "not merged"
    tidy = rec("#1", kind=change_log.BOOKKEEPING)
    assert change_log.stage_status(log, tidy, "qa")["label"] == "not needed"
    assert change_log.label_of("deploy", change_log.PASSED) == "deployed"
    assert change_log.label_of("ci", "something new") == "not tracked"


# --- flags ----------------------------------------------------------------------------------------


def test_a_pr_closed_without_merging_is_flagged_unless_another_did_its_work():
    lost = rec("#1", state=change_log.CLOSED)
    replaced = rec("#2", state=change_log.CLOSED, superseded_by="#3")
    tidy = rec("#4", state=change_log.CLOSED, kind=change_log.BOOKKEEPING)
    log = log_of(lost, replaced, tidy)
    [said] = change_log.flags(log, [lost], NOW)
    assert "#1 was closed without being merged" in said["text"] and said["detail"] == "title #1"
    assert change_log.flags(log, [replaced], NOW) == []
    assert change_log.flags(log, [tidy], NOW) == []


def test_a_revert_is_flagged_until_a_reland_merges_after_it():
    original = rec("#1", merged="2026-12-10T00:00:00Z")
    revert = rec("#2", kind=change_log.REVERT, follows="#1", merged="2026-12-11T00:00:00Z")
    log = log_of(original, revert)
    [said] = change_log.flags(log, [original, revert], NOW)
    assert said["text"] == "#1 was merged, then undone by #2, and never put back."
    assert said["raised"] == "2026-12-11T00:00:00Z"
    reland = rec("#3", kind=change_log.RELAND, follows="#1", merged="2026-12-12T00:00:00Z")
    assert change_log.flags(log, [original, revert, reland], NOW) == []


def test_a_red_is_flagged_once_it_has_stood_a_day_and_a_reported_qa_at_once():
    fresh = rec("#1", stages={"ci": failed((NOW - _dt.timedelta(hours=2)).isoformat())})
    stale = rec("#2", stages={"health": failed((NOW - change_log.STUCK).isoformat(), "crash")})
    gave_up = rec("#3", stages={"qa": {"status": change_log.REPORTED, "detail": "4 LU apart"}})
    log = log_of(fresh, stale, gave_up)
    assert change_log.flags(log, [fresh], NOW) == []
    [said] = change_log.flags(log, [stale], NOW)
    assert said["text"].startswith("Since Dec 13, the health check") and "#2" in said["text"]
    assert said["raised"] == NOW.isoformat(), "it became a flag a day after the red"
    [reported] = change_log.flags(log, [gave_up], NOW)
    assert "#3" in reported["text"] and reported["detail"] == "4 LU apart"


def test_a_flag_keeps_commits_and_raw_output_out_of_its_sentence():
    raw = "devkit: scripts/run-tests.py exited 124 naming no failing test"
    red = rec("#1", stages={"medium": failed((NOW - change_log.STUCK).isoformat(), raw)})
    [said] = change_log.flags(log_of(red), [red], NOW)
    for words in (said["label"], said["text"], said["next"]):
        assert raw not in words and "b" * 7 not in words and "edium" not in words
    assert raw in said["detail"] and "b" * 9 in said["detail"]


def test_a_flag_raised_after_the_owner_looked_shows_again():
    early = {"text": "a", "raised": "2026-12-10T00:00:00Z"}
    late = {"text": "b", "raised": "2026-12-12T00:00:00Z"}
    undated = {"text": "c", "raised": ""}
    seen = {"at": "2026-12-11T00:00:00Z"}
    assert change_log.unseen([early, late, undated], seen) == [late]
    assert change_log.unseen([early, late], {}) == [early, late]


# --- the view --------------------------------------------------------------------------------------


def test_a_chain_is_red_while_flagged_and_a_seen_flag_stops_counting():
    original = rec("#1", stages={"ci": passed()})
    revert = rec("#2", kind=change_log.REVERT, follows="#1", stages={"ci": passed()})
    log = log_of(original, revert, tiers={"ci": True})
    chain = change_log.chain_view(log, "#1", [original, revert], NOW)
    assert chain["state"] == "fail" and chain["flags"] and len(chain["members"]) == 2
    original["acked"] = {"at": "x", "why": "on purpose", "flags": []}
    seen = change_log.chain_view(log, "#1", [original, revert], NOW)
    assert seen["flags"] == [] and seen["acked"]["why"] == "on purpose" and seen["state"] == "ok"


def test_a_chain_takes_its_stages_from_its_latest_merged_member():
    red = rec("#1", stages={"ci": failed(NOW.isoformat())}, merged="2026-12-13T00:00:00Z")
    fix = rec(
        "#2",
        follows="#1",
        kind=change_log.FIX,
        stages={"ci": passed()},
        merged="2026-12-13T05:00:00Z",
    )
    log = log_of(red, fix, tiers={"ci": True, "e2e": True})
    chain = change_log.chain_view(log, "#1", [red, fix], NOW)
    assert chain["stages"]["ci"]["status"] == change_log.PASSED
    assert chain["stages"]["e2e"]["status"] == change_log.PENDING and chain["state"] == "warn"
    assert chain["members"][1]["kind"] == change_log.FIX and not chain["bookkeeping"]


def test_a_long_description_is_cut_for_the_page():
    long = rec("#1", body="x" * (change_log.BODY_SHOWN + 50))
    chain = change_log.chain_view(log_of(long), "#1", [long], NOW)
    assert len(chain["members"][0]["body"]) == change_log.BODY_SHOWN + 1


def test_the_view_shows_recent_changes_newest_first_and_flagged_ones_at_any_age(tmp_path):
    old = (NOW - _dt.timedelta(days=change_log.VIEW_DAYS + 5)).isoformat()
    log = log_of(
        rec("#1", merged=old),
        rec("#2", merged=old, state=change_log.CLOSED, closed=old),
        rec("#3", merged="2026-12-12T00:00:00+00:00"),
        rec("#4", merged="2026-12-13T00:00:00+00:00", kind=change_log.BOOKKEEPING),
    )
    change_log.save(log, tmp_path)
    seen = change_log.view(tmp_path, NOW)
    assert seen == change_log.view_of([log], NOW), "the files are the only thing `view` adds"
    assert [c["key"] for c in seen["changes"]] == ["#4", "#3", "#2"], "#1 is old and unflagged"
    assert seen["attention"] == 1 and seen["changes"][0]["bookkeeping"]
    assert seen["projects"][0]["project"] == "tv"
    assert [s["key"] for s in seen["stages"]] == list(change_log.STAGES)
    assert all(s["about"] and s["name"] != "Medium" for s in seen["stages"])
    none = change_log.view(tmp_path / "none", NOW)
    assert (none["projects"], none["changes"], none["attention"]) == ([], [], 0)
