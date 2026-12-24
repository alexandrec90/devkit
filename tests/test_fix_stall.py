"""`scripts/fix_stall.py`: a hold, a cap or a skip that has lasted a day is filed."""

from __future__ import annotations

import datetime as _dt
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import fix_cycle
import fix_plan
import fix_red
import fix_stall

NOW = _dt.datetime(2026, 9, 26, 12, 0, tzinfo=_dt.UTC)


def line(hours_ago: float, waiting: dict | None = None, skipped: dict | None = None) -> dict:
    when = (NOW - _dt.timedelta(hours=hours_ago)).isoformat(timespec="seconds")
    return {"when": when, "waiting": waiting or {}, "skipped": skipped or {}}


# A hold nothing else tracks: a red local run the scheduled one is to re-test.
HELD = {"carameli #8": "Medium Tier failing on main: the next scheduled local run re-tests the tip"}


def test_a_wait_is_dated_from_the_start_of_its_unbroken_run():
    history = [line(50, HELD), line(40), line(30, HELD), line(20, HELD), line(0, HELD)]
    assert fix_stall.streaks(history, "waiting") == {
        "carameli #8": (history[2]["when"], HELD["carameli #8"])
    }


def test_a_wait_past_a_day_is_filed_with_its_reason():
    history = [line(30, HELD), line(0, HELD)]
    [found] = fix_stall.stalled(history, NOW)
    assert (found.kind, found.project) == ("stalled", "carameli")
    assert found.detail.startswith(
        f"waiting since {history[0]['when'][:16]}: carameli #8 -- Medium"
    )


def test_a_wait_under_a_day_is_not():
    assert fix_stall.stalled([line(20, HELD), line(0, HELD)], NOW) == []


def test_a_hold_for_the_nightly_run_is_given_a_second_night():
    # 09f80e67: tvshell's red local e2e was held at 09:00 for a job that fires once a day,
    # and filed at 09:00 the next day while that day's run was still waiting for the PC to
    # go idle. One cadence is not a stall; two nights with no re-test is.
    failure = fix_plan.Failure(
        kind=fix_plan.LOCAL, project="tvshell", number=0, title="", url="", base="main"
    )
    name = f"tvshell {fix_plan.name_of(failure)}"
    assert name.endswith(f"({fix_plan.LOCAL_E2E_NAME})")
    held = {name: "Local E2E failing: the next scheduled local run re-tests the tip"}
    assert fix_stall.stalled([line(30, held), line(0, held)], NOW) == []
    [found] = fix_stall.stalled([line(49, held), line(0, held)], NOW)
    assert found.project == "tvshell" and name in found.detail
    # The medium tier re-tests within minutes, so a day of its hold is still a stall.
    tier = fix_plan.Failure(
        kind=fix_plan.LOCAL,
        project="tvshell",
        number=0,
        title="",
        url="",
        base="main",
        workflow=fix_plan.MEDIUM_TIER,
    )
    medium = f"tvshell {fix_plan.name_of(tier)}"
    assert fix_stall.stall_after(medium) == fix_stall.STALL_AFTER
    assert len(fix_stall.stalled([line(30, {medium: "x"}), line(0, {medium: "x"})], NOW)) == 1


def test_a_wait_on_a_site_that_is_down_is_given_three_days():
    """eec9c73c: no session can mend another company's site, and one a day was sent."""
    down = {"d2-trader origin/main": "waits on https://d2runewizard.com/api/x: no answer"}
    assert fix_stall.stalled([line(30, down), line(0, down)], NOW) == []
    [found] = fix_stall.stalled([line(73, down), line(0, down)], NOW)
    assert found.project == "d2-trader" and "d2runewizard.com" in found.detail
    merge = {"d2-trader origin/main": "waits on https://github.com/o/r/pull/5: open"}
    assert len(fix_stall.stalled([line(30, merge), line(0, merge)], NOW)) == 1


def test_a_pass_whose_code_moved_is_judged_by_the_wait_before_it():
    """9c71ef10: one pass's `CODE_MOVED` hold on a day-long site wait filed it at a day,
    its shas in the detail, though the site wait's own leeway is three days."""
    name = "d2-trader origin/main"
    down = {name: "waits on https://d2runewizard.com/api/x: no answer"}
    moved = {name: f"{fix_cycle.CODE_MOVED} 58667e477..fe08d0f57 mid-pass; rerun"}
    history = [line(30, down), line(10, moved), line(1, down), line(0, moved)]
    assert fix_stall.streaks(history, "waiting") == {name: (history[0]["when"], down[name])}
    assert fix_stall.stalled(history, NOW) == []
    [found] = fix_stall.stalled([line(73, down), line(0, moved)], NOW)
    assert "d2runewizard.com" in found.detail and "58667e477" not in found.detail
    # A run of nothing but moved passes has nothing else to name.
    assert fix_stall.streaks([line(2, moved), line(0, moved)], "waiting")[name][1] == moved[name]


def test_only_a_moved_code_hold_is_an_interruption():
    assert fix_stall.interruption(f"{fix_cycle.CODE_MOVED} a..b mid-pass; rerun")
    assert not fix_stall.interruption("waits on https://d2runewizard.com/api/x: no answer")
    assert not fix_stall.interruption(None)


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


def test_a_hold_behind_the_harness_or_an_adoption_is_not_a_stall():
    """39517cbb, 4e79a5bd: carameli #526, held a day behind the red harness and then behind
    its adoption #530, was filed as a stall on the harness ledger -- which kept the harness
    red, so #526 stayed held and #530 with it. Each waits on a finding already worked."""
    harness = fix_cycle.Harness(clean=False, reasons=("1 harness failure(s) open",))
    adopting = fix_cycle.Harness(clean=True, reasons=(), adopting=("carameli",))
    pr = fix_plan.Failure(fix_plan.PR, "carameli", 526, "chore(deps): bump", "u", head="b")
    held = {}
    for state in (harness, adopting):
        decision = fix_plan.Decision(fix_plan.DISPATCH, "red", (pr,))
        [(_, why)] = fix_cycle.phase([decision], {}, state)[1]
        held[f"carameli #{len(held)}"] = why
    assert fix_stall.stalled([line(48, held), line(0, held)], NOW) == []
    assert all(fix_stall.tracked(why) for why in held.values())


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


class Row:
    def __init__(self, detail: str):
        self.fields = {"detail": detail}


def test_waited_name_reads_the_name_back_out_of_a_filed_stall():
    [found] = fix_stall.stalled([line(30, HELD), line(0, HELD)], NOW)
    assert fix_stall.waited_name(f"{found.kind}: {found.detail}") == "carameli #8"
    assert fix_stall.waited_name("stalled: waiting since x: no reason") == ""
    assert fix_stall.waited_name("push-failed: waiting since x: a -- b") == ""
    assert fix_stall.waited_name("stalled: held since x: a -- b") == ""
    assert fix_stall.waited_name("") == ""


def test_a_stall_ends_when_the_newest_pass_stops_making_its_wait():
    kept = Row("stalled: waiting since 2026-09-24T12:00: carameli #8 -- held")
    gone = Row("stalled: skipped since 2026-09-24T12:00: devkit #410 -- red by construction")
    other = Row("push-failed: carameli: rejected")
    history = [line(30, HELD, {"devkit #410": "red"}), line(0, HELD)]
    assert fix_stall.ended(history, [kept, gone, other]) == [gone]
    assert fix_stall.ended([], [kept, gone]) == [], "no history proves nothing"


def test_a_disk_hold_naming_a_persons_step_is_no_stall_and_ends_one():
    """9905d1cc: devkit's medium-tier hold for a drive only a person could free was filed
    as a stall 14 times, and the open one was never retired."""
    name = "devkit origin/main (medium tier)"
    plain = {name: f"held -- {fix_plan.RETEST_HELD_FOR_DISK}"}
    person = {name: f"held -- {fix_red.RETEST_HELD_FOR_PERSON}"}
    old = [line(60, plain), line(30, plain)]
    assert fix_stall.stalled([*old, line(0, plain)], NOW), "the bare disk hold still stalls"
    assert fix_stall.stalled([*old, line(0, person)], NOW) == []
    row = Row(f"stalled: waiting since 2026-12-07T22:14: {name} -- x")
    assert fix_stall.ended([*old, line(0, plain)], [row]) == []
    assert fix_stall.ended([*old, line(0, person)], [row]) == [row]


def test_history_reads_skip_junk_and_a_missing_file_is_empty(tmp_path):
    path = tmp_path / "h.jsonl"
    assert fix_stall.read_history(path) == []
    path.write_text(json.dumps(line(1, HELD)) + "\nnot json\n[1]\n", encoding="utf-8")
    assert len(fix_stall.read_history(path)) == 1
    assert fix_stall.streaks([{"when": "x"}], "waiting") == {}, "an older line with no names"


def test_a_switched_off_fire_neither_ends_a_wait_nor_retires_its_row(tmp_path):
    """An off row names no wait because it looked at none."""
    off = fix_cycle.off_line(NOW)
    path = tmp_path / "h.jsonl"
    rows = [json.dumps(line(30, HELD)), off, json.dumps(line(1, HELD)), off]
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    history = fix_stall.read_history(path)
    assert history == [line(30, HELD), line(1, HELD)]
    assert fix_cycle.judged([json.loads(off)]) == []
    assert len(fix_stall.stalled(history, NOW)) == 1


def blocked(hours_ago: float, adopting=(), harness: object = "clean") -> dict:
    """A pass whose every hold names an exempt blocker, as on 2026-12-01."""
    row = line(hours_ago, {"roguelike #5": f"{fix_cycle.HELD_FOR_ADOPTION} roguelike"})
    row.update(adopting=list(adopting), harness=harness)
    return row


def state(adopting=(), reasons=()) -> fix_cycle.Harness:
    """This pass's own verdict, as `fix_cycle.harness_state` returns it."""
    return fix_cycle.Harness(not reasons, tuple(reasons), tuple(adopting))


def test_an_adoption_unmerged_for_hours_is_filed_though_its_holds_are_exempt():
    """2026-12-01: ten green v0.11.111 adoptions sat unmerged from 08:00 into the night,
    every pass's waits naming the exempt adoption hold, and nothing was filed."""
    history = [blocked(h, adopting=("roguelike", "tvshell")) for h in (4, 2)]
    found = fix_stall.blocking(history, NOW, state(("roguelike", "tvshell")))
    assert fix_stall.stalled(history, NOW) == [], "the waits' check files no blocker"
    assert [(f.project, f.kind) for f in found] == [
        ("roguelike", "stalled"),
        ("tvshell", "stalled"),
    ]
    assert found[0].detail.startswith(
        f"{fix_stall.BLOCKING} since {history[0]['when'][:16]}: roguelike adoption -- "
    )
    assert "#5" not in found[0].detail, "one finding per blocker, not per PR behind it"


def test_blockers_names_each_adoption_and_a_red_harness_and_nothing_for_junk():
    row = blocked(0, adopting=("roguelike", "tvshell"), harness=["1 harness failure(s) open"])
    assert fix_stall.blockers(row) == {
        "roguelike adoption": fix_stall.ADOPTION_WHY,
        "tvshell adoption": fix_stall.ADOPTION_WHY,
        fix_stall.HARNESS_BLOCKER: fix_stall.harness_why(["1 harness failure(s) open"]),
    }
    assert fix_stall.blockers(blocked(0)) == {}, "a clean harness and no adoption"
    assert fix_stall.blockers({"adopting": "roguelike", "harness": []}) == {}, "wrong shapes"
    assert fix_stall.blockers({}) == {}


def test_a_blocker_younger_than_its_threshold_is_not_filed():
    history = [blocked(h, adopting=("roguelike",)) for h in (2, 1)]
    assert fix_stall.blocking(history, NOW, state(("roguelike",))) == []


def test_a_blockers_run_starts_after_the_last_pass_without_it():
    history = [blocked(10, adopting=("roguelike",)), blocked(5), blocked(1, ("roguelike",))]
    history.append(blocked(0, adopting=("roguelike",)))
    assert fix_stall.blocker_streaks(history) == {
        "roguelike adoption": (history[2]["when"], fix_stall.ADOPTION_WHY)
    }
    assert fix_stall.blocking(history[:-1], NOW, state(("roguelike",))) == []


def test_a_red_harness_held_for_hours_is_one_finding_on_devkit():
    history = [blocked(h, harness=["1 harness failure(s) open"]) for h in (6, 3)]
    history[1]["harness"] = ["2 harness failure(s) open"]
    [found] = fix_stall.blocking(history, NOW, state(reasons=["1 harness failure(s) open"]))
    assert found.project == "devkit"
    assert found.detail == (
        f"{fix_stall.BLOCKING} since {history[0]['when'][:16]}: "
        f"{fix_stall.HARNESS_BLOCKER} -- "
        f"{fix_stall.harness_why(['1 harness failure(s) open'])}"
    ), "no count in the detail: a finding is deduped by it"
    assert "2 harness" not in found.detail and "1 harness" not in found.detail


def test_the_harness_blocker_says_what_is_red_and_not_a_gate_that_is_green():
    """bc3bd7ff: devkit's gate was green and only harness-classed project failures were
    open, yet the finding said "the harness gate has stayed red"."""
    failures = fix_stall.harness_why(["3 harness failure(s) open"])
    assert "harness-classed failures are open" in failures
    assert "gate" not in failures.split("red because", 1)[1]
    assert "harness gate" not in failures
    gate = fix_stall.harness_why(["devkit's default-branch gate is red"])
    assert gate.endswith("red because devkit's default-branch gate is red")
    both = fix_stall.harness_why(
        ["1 harness failure(s) open", "devkit's default-branch gate could not be read"]
    )
    assert "failures are open" in both and "could not be read" in both
    assert fix_stall.harness_why(["something new"]) == fix_stall.HARNESS_WHY
    assert fix_stall.harness_why(["1 harness failure(s) open"]) == failures, "no count"
    assert fix_stall.blocking([blocked(6, harness="clean")], NOW, state()) == []


def test_a_blocker_this_pass_no_longer_sees_is_not_filed_off_the_line_before():
    """2026-12-01, 21:44: personal-website #10 merged and devkit's gate went green after
    the 21:32 pass, whose line still carried both; the 21:44 pass filed both as stalled
    off that line, and the devkit session was sent at blockers already gone."""
    red = ["devkit's default-branch gate is red"]
    history = [blocked(h, adopting=("personal-website",), harness=red) for h in (14, 7, 0.2)]
    assert fix_stall.blocking(history, NOW, state()) == []
    [found] = fix_stall.blocking(history, NOW, state(("personal-website",)))
    assert found.project == "personal-website", "what this pass still sees is filed"


def test_a_blocker_stall_reads_back_and_ends_when_the_blocker_is_gone():
    history = [blocked(h, adopting=("roguelike",)) for h in (4, 0)]
    [found] = fix_stall.blocking(history[:1], NOW, state(("roguelike",)))
    row = Row(f"{found.kind}: {found.detail}")
    assert fix_stall.waited_name(row.fields["detail"]) == "roguelike adoption"
    assert fix_stall.ended(history, [row]) == []
    assert fix_stall.ended([*history, blocked(-1)], [row]) == [row]
