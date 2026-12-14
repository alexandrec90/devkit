"""`scripts/change_links.py`: the trail's records, and which PR follows which."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import change_links  # noqa: E402 - after the sys.path insert, as every script test
import change_log  # noqa: E402 - after the sys.path insert, as every script test


def pr(number: int, title: str, **fields) -> dict:
    base = {
        "number": number,
        "title": title,
        "body": "",
        "url": f"https://github.com/o/tv/pull/{number}",
        "headRefName": f"feature-{number}",
        "state": "MERGED",
        "createdAt": f"2026-12-{10 + number:02d}T10:00:00Z",
        "mergedAt": f"2026-12-{10 + number:02d}T11:00:00Z",
        "closedAt": f"2026-12-{10 + number:02d}T11:00:00Z",
        "mergeCommit": {"oid": f"{number}" * 40},
        "author": {"login": "alex"},
    }
    return {**base, **fields}


def records_of(*prs: dict) -> dict:
    records: dict = {}
    for one in prs:
        change_links.upsert_pr(records, one)
    return records


@pytest.mark.parametrize(
    ("fields", "kind"),
    [
        ({"title": "Tidy: format"}, change_log.BOOKKEEPING),
        ({"title": "Adopt devkit v0.11.130 (8 vendored file(s))"}, change_log.BOOKKEEPING),
        ({"title": 'Revert "Tell a task (#1039)"'}, change_log.REVERT),
        ({"title": "Reland: tell a task"}, change_log.RELAND),
        ({"title": "Fix it", "headRefName": "agent/qa-tvshell-1214"}, change_log.QA_FIX),
        (
            {"title": "Wake the monitors", "headRefName": "agent/fix-runtime-health-1213"},
            change_log.FIX,
        ),
        ({"title": "Add a leveller", "headRefName": "land/add-a-leveller"}, change_log.CHANGE),
    ],
)
def test_each_pr_is_known_for_what_it_is(fields, kind):
    assert change_links.kind_of(fields) == kind


def test_bare_titles_match_across_a_number_and_a_reland_prefix():
    assert change_links.bare("Tell a task (#1039)") == change_links.bare("Reland: tell a task")


def test_a_refreshed_pr_keeps_what_was_observed_of_it():
    records = records_of(pr(1, "Add a leveller", state="OPEN", mergeCommit=None))
    records["#1"]["stages"]["ci"] = {"status": "passed"}
    record = change_links.upsert_pr(records, pr(1, "Add a leveller", body="x" * 5000))
    assert record["state"] == change_log.MERGED and record["sha"] == "1" * 40
    assert record["stages"] == {"ci": {"status": "passed"}}
    assert len(record["body"]) == change_links.BODY_KEPT
    assert change_links.upsert_pr(records, pr(1, "x", state="CLOSED"))["state"] == change_log.CLOSED


def test_a_commit_with_no_pr_is_bookkeeping_or_was_pushed_directly():
    records: dict = {}
    tidy = change_links.upsert_direct(
        records, "a" * 40, "2026-12-13T10:00:00-05:00", "Release v0.11.130"
    )
    pushed = change_links.upsert_direct(
        records, "b" * 40, "2026-12-13T10:00:00-05:00", "Hotfix the tray"
    )
    assert tidy["kind"] == change_log.BOOKKEEPING and pushed["kind"] == change_log.DIRECT
    assert pushed["key"] == "commit:" + "b" * 12 and pushed["state"] == change_log.MERGED


def test_set_link_never_relinks_never_links_to_itself_or_to_nothing():
    records = records_of(pr(1, "a"), pr(2, "b"), pr(3, "c"))
    change_links.set_link(records["#2"], "#1", "first", records)
    change_links.set_link(records["#2"], "#3", "second", records)
    change_links.set_link(records["#3"], "#3", "self", records)
    change_links.set_link(records["#3"], "#99", "nowhere", records)
    assert records["#2"]["follows"] == "#1" and records["#2"]["link_why"] == "first"
    assert "follows" not in records["#3"]


def test_a_follows_line_links_and_wins_over_any_other_link():
    records = records_of(
        pr(1, "Add a leveller"),
        pr(2, "Fix the leveller", headRefName="agent/fix-x-1212", body="Why.\n\nFollows: #1\n"),
    )
    records["#2"]["follows"] = "#9"
    change_links.link(records, [])
    assert (
        records["#2"]["follows"] == "#1"
        and records["#2"]["link_why"] == "named on its Follows line"
    )


def test_the_follows_line_every_shipping_instruction_teaches_is_the_one_read_here():
    """A session writes the line `/land` or the ship intent told it to; a spelling the
    parser does not read would leave every follow-up unlinked, with nothing red."""
    for path in (".claude/skills/land/SKILL.md", ".claude/ship-intent.md"):
        text = (REPO_ROOT / path).read_text(encoding="utf-8")
        assert "`Follows: #N`" in text, path
    assert change_links.FOLLOWS.search("Why it broke.\n\nFollows: #1039\n").group(1) == "1039"
    assert change_links.FOLLOWS.search("follows: #7").group(1) == "7"


def test_a_revert_follows_what_it_reverted_and_a_reland_follows_that_too():
    records = records_of(
        pr(1, "Tell a task whether its PC is on the tailnet"),
        pr(2, 'Revert "Tell a task whether its PC is on the tailnet (#1)"'),
        pr(3, "Reland: tell a task whether its PC is on the tailnet"),
    )
    change_links.link(records, [])
    assert records["#2"]["follows"] == "#1" and records["#2"]["link_why"] == "reverts #1"
    assert records["#3"]["follows"] == "#1" and "relands #1" in records["#3"]["link_why"]


def test_robo_qas_fix_follows_the_batch_it_failed_with_what_qa_saw():
    history = [
        {"result": "fail", "prs": [2, 1], "at": "2026-12-01T09:00:00", "why": "stale"},
        {"result": "pass", "prs": [3], "at": "2026-12-12T09:00:00", "why": "fine"},
        {"result": "fail", "prs": [4, 2], "at": "2026-12-13T09:00:00", "why": "music 5 LU over"},
    ]
    records = records_of(
        pr(2, "a"), pr(4, "b"), pr(5, "Level the speaker", headRefName="agent/qa-tvshell-1214")
    )
    assert change_links.qa_failure(records["#5"], history)["why"] == "music 5 LU over"
    change_links.link(records, history)
    assert records["#5"]["follows"] == "#2"
    assert records["#5"]["link_why"] == "robo QA failed: music 5 LU over"


def test_local_turns_githubs_utc_into_robo_qas_naive_local_time():
    stamp = change_links.local("2026-12-13T10:00:00Z")
    assert "+" not in stamp and stamp.startswith("2026-12-1")
    assert change_links.local("garbage") == "garbage"


def test_a_closed_pr_is_superseded_by_a_merged_one_that_did_its_work():
    records = records_of(
        pr(1, "Add a leveller", state="CLOSED", mergeCommit=None),
        pr(2, "Add a leveller"),
        pr(3, "Drop the tray", state="CLOSED", mergeCommit=None, headRefName="drop-tray"),
        pr(4, "Drop the tray icon", headRefName="drop-tray"),
        pr(5, "Lost work", state="CLOSED", mergeCommit=None),
    )
    assert change_links.superseder(records, records["#1"]) == "#2"
    change_links.mark_superseded(records)
    assert records["#3"]["superseded_by"] == "#4"
    assert records["#5"]["superseded_by"] == ""
