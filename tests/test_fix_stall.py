"""`scripts/fix_stall.py`: a hold, a cap or a skip that has lasted a day is filed."""

from __future__ import annotations

import datetime as _dt
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import fix_stall

NOW = _dt.datetime(2026, 9, 26, 12, 0, tzinfo=_dt.UTC)


def line(hours_ago: float, waiting: dict | None = None, skipped: dict | None = None) -> dict:
    when = (NOW - _dt.timedelta(hours=hours_ago)).isoformat(timespec="seconds")
    return {"when": when, "waiting": waiting or {}, "skipped": skipped or {}}


HELD = {"carameli #8": "held until the harness is clean: devkit's gate is red"}


def test_a_wait_is_dated_from_the_start_of_its_unbroken_run():
    history = [line(50, HELD), line(40), line(30, HELD), line(20, HELD), line(0, HELD)]
    assert fix_stall.streaks(history, "waiting") == {
        "carameli #8": (history[2]["when"], HELD["carameli #8"])
    }


def test_a_wait_past_a_day_is_filed_with_its_reason():
    history = [line(30, HELD), line(0, HELD)]
    [found] = fix_stall.stalled(history, NOW)
    assert (found.kind, found.project) == ("stalled", "carameli")
    assert found.detail.startswith(f"waiting since {history[0]['when'][:16]}: carameli #8 -- held")


def test_a_wait_under_a_day_is_not():
    assert fix_stall.stalled([line(20, HELD), line(0, HELD)], NOW) == []


def test_a_long_skip_is_a_release_or_a_sweep_that_is_not_happening():
    skip = {"devkit #410": "red by construction: a release PR fails the newest-tag test"}
    [found] = fix_stall.stalled([line(48, skipped=skip), line(0, skipped=skip)], NOW)
    assert found.detail.startswith("skipped since") and "devkit #410" in found.detail


def test_what_another_part_of_the_loop_already_tracks_is_not_filed_twice():
    tracked = {
        "a #1": "escalated: the devkit session has it on the harness ledger",
        "b #2": "backing off: retried at max effort after 2026-09-27 12:00",
        "c #3": "held until the devkit session in C:/t finishes",
        # A full Dependabot cap frees itself; filed, it would send the devkit session it saves.
        "d dependabot": f"{fix_stall.fix_budget.DAILY_CAPPED}: 2 of 2 sessions sent in the last 24h",
    }
    assert fix_stall.stalled([line(72, tracked), line(0, tracked)], NOW) == []
    assert all(fix_stall.tracked(why) for why in tracked.values())
    assert not fix_stall.tracked(HELD["carameli #8"]) and not fix_stall.tracked(None)


def test_a_skip_naming_a_persons_step_is_the_persons_not_a_stall():
    """2026-11-01: five PRs GitHub refused over billing were each filed as a stall that
    carried the step, so the tray showed the account's one step six times."""
    why = (
        "4 checks failing: Lint / refused by the account's Actions billing; GitHub refused "
        f"-- {fix_stall.fix_findings.triage.PERSON_STEP} settle the GitHub account's billing"
    )
    skip = {"productivity-tracker #3": why, "social-scraper #108": why}
    assert fix_stall.stalled([line(48, skipped=skip), line(0, skipped=skip)], NOW) == []
    assert fix_stall.tracked(why)


def test_a_tracked_wait_breaks_the_run_an_untracked_one_is_dated_from():
    # data-lake dependabot, 2026-10-05: a session sent, then a day under the Dependabot
    # cap, then half an hour behind a red harness -- filed as a day-long harness hold.
    sent = {"carameli #8": "already dispatched at 2026-09-25T06:00:05+00:00"}
    capped = {"carameli #8": f"{fix_stall.fix_budget.DAILY_CAPPED}: 2 of 2 sessions sent"}
    history = [line(30, HELD), line(26, sent), line(20, capped), line(0.5, HELD), line(0, HELD)]
    assert fix_stall.streaks(history, "waiting") == {
        "carameli #8": (history[3]["when"], HELD["carameli #8"])
    }
    assert fix_stall.stalled(history, NOW) == []


def test_history_reads_skip_junk_and_a_missing_file_is_empty(tmp_path):
    path = tmp_path / "h.jsonl"
    assert fix_stall.read_history(path) == []
    path.write_text(json.dumps(line(1, HELD)) + "\nnot json\n[1]\n", encoding="utf-8")
    assert len(fix_stall.read_history(path)) == 1
    assert fix_stall.streaks([{"when": "x"}], "waiting") == {}, "an older line with no names"


def passes(count: int, held: int, hours: float = 30) -> list[dict]:
    """`count` passes spread over `hours`, the newest `held` of them holding for memory."""
    rows = []
    for index in range(count):
        row = line(hours * (count - 1 - index) / (count - 1))
        if index >= count - held:
            row["capped"] = [f"devkit #{index} -- {fix_stall.HELD_FOR_MEMORY}: 1900 MB free"]
        rows.append(row)
    return rows


def test_a_day_of_memory_holds_is_one_finding_about_the_machine():
    """2026-11-08: #750 was held for memory ~60 passes, but each send reset its own
    streak, so nothing was filed while the machine starved every session."""
    [found] = fix_stall.memory_starved(passes(60, 55), NOW)
    assert (found.kind, found.project) == ("memory-starved", "devkit")
    assert "MEMORY_FLOOR_MB" in found.detail and "rather than lowering the floor" in found.detail
    assert found in fix_stall.stalled(passes(60, 55), NOW)


def test_its_detail_is_the_same_on_every_pass_so_it_stays_one_group():
    first = fix_stall.memory_starved(passes(60, 55), NOW)
    later = fix_stall.memory_starved(passes(61, 61), NOW + _dt.timedelta(hours=5))
    assert [f.detail for f in first] == [f.detail for f in later]
    assert not any(ch.isdigit() for ch in first[0].detail)


def test_occasional_memory_holds_are_not_starvation():
    assert fix_stall.memory_starved(passes(60, 20), NOW) == []


def test_history_younger_than_a_day_says_nothing_yet():
    assert fix_stall.memory_starved(passes(20, 20, hours=10), NOW) == []
    assert fix_stall.memory_starved([], NOW) == []


def test_an_unreadable_pass_or_capped_field_is_not_counted():
    rows = passes(60, 55)
    rows[-1]["capped"] = "not a list"
    rows.insert(-1, {"when": "garbage", "capped": [fix_stall.HELD_FOR_MEMORY]})
    assert fix_stall.memory_starved(rows, NOW) != []
    assert not fix_stall._within("garbage", NOW, fix_stall.STALL_AFTER)


def test_the_hold_text_is_the_one_fix_send_writes():
    import fix_send

    assert fix_stall.HELD_FOR_MEMORY == fix_send.HELD_FOR_MEMORY
