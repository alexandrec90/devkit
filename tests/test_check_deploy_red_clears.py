"""checks/deploy_red_clears_span.py: the measure robo QA deferred devkit #1209 to."""

from __future__ import annotations

import datetime as _dt
import json
import subprocess
from collections.abc import Sequence
from pathlib import Path

import acceptance as ac
import fix_cycle
import fix_ledger
import fix_plan
import harness_events
import pytest
from support import load_script

span = load_script("checks/deploy_red_clears_span.py")

DEPLOY_SENT = f"{span.DEPLOY} -- {span.DISPATCHED}"
HEALTH_SENT = f"{span.HEALTH} -- {span.DISPATCHED}"
CHECK = Path(__file__).resolve().parents[1] / ac.CHECKS_DIR / "deploy-red-clears.toml"
FINDING = f"2026-12-20T09:00:00+00:00\t{span.FINDING}\tdetail=something else"


def at(hour: float, day: int = 24) -> str:
    start = _dt.datetime(2026, 12, day, tzinfo=_dt.UTC)
    return (start + _dt.timedelta(hours=hour)).isoformat()


def said(record: dict, history: Sequence[dict], events: Sequence[str] = ()) -> str:
    parts = [
        json.dumps(record, indent=2),
        "\n".join(map(json.dumps, history)),
        "\n".join([FINDING, *events]),
    ]
    return f"\n{span.SEPARATOR}\n".join(parts)


def red(finished: str, last_passed: str = "") -> dict:
    return {"status": "failed", "finished": finished, "last_passed": last_passed}


def clean(finished: str) -> dict:
    return {"status": "passed", "finished": finished}


def ran(when: str, *sent: str) -> dict:
    """A pass that found no deploy red, unless it sent a fixer at one."""
    return {"when": when, "sent": list(sent), "waiting": {}, "capped": [], "skipped": {}}


def waited(when: str, *sent: str) -> dict:
    return {**ran(when, *sent), "waiting": {span.DEPLOY: "already dispatched"}}


def escalated(when: str) -> str:
    return f"{when}\t{span.FINDING}\t{span.ESCALATED}: 2 fixer session(s) left it red"


# The deploy clears at 10:00 on the 24th, goes red with the next merge, and gets one fixer.
ONE_FIXER = [ran(at(10)), waited(at(12), DEPLOY_SENT), waited(at(13))]
RED_AGAIN = red(at(13), at(9.5))


def test_the_next_reds_fixer_after_a_clean_deploy_is_the_case():
    found = span.readings(said(RED_AGAIN, ONE_FIXER))
    assert found == {**span.NOTHING, "reached": 1, "cleared": 1, "fixers_after_clean": 1}


def test_a_switched_off_pass_says_nothing_about_the_deploy():
    """Its row names no red, which would otherwise read as the deploy having cleared."""
    off = {"when": at(12.5), "mode": fix_cycle.OFF}
    assert span.readings(said(RED_AGAIN, [*ONE_FIXER, off])) == span.readings(
        said(RED_AGAIN, ONE_FIXER)
    )
    assert span.rows(json.dumps(off)) == []


def test_a_clean_deploy_alone_has_not_tested_the_count():
    found = span.readings(said(clean(at(9.5)), [ran(at(10))]))
    assert found == {**span.NOTHING, "reached": 1, "cleared": 1}


def test_a_fixer_at_the_red_of_the_day_it_merged_is_not_the_case():
    """That red was counted by the old rule and had not cleared: 2026-12-23, 23:32 local."""
    history = [ran(at(4, 23)), waited(at(4.6, 23), DEPLOY_SENT)]
    record = red(at(4.5, 23), at(2, 21))
    found = span.readings(said(record, history, [escalated(at(4.1, 23))]))
    assert found == {**span.NOTHING, "reached": 1}


def test_the_case_outlives_the_clean_deploy_that_follows_it():
    found = span.readings(said(clean(at(15)), [*ONE_FIXER, ran(at(15.5))]))
    assert (found["cleared"], found["fixers_after_clean"]) == (1, 1)


@pytest.mark.parametrize("later", [False, True], ids=["while red", "after a later clean deploy"])
def test_both_symptoms_count_whatever_deployed_since(later):
    """What failed the first check: one clean deploy after them set both counts to 0."""
    history = [*ONE_FIXER, waited(at(14), HEALTH_SENT), ran(at(15))]
    record = RED_AGAIN
    if later:
        history, record = [*history, ran(at(18))], clean(at(17))
    found = span.readings(said(record, history, [escalated(at(15.05))]))
    assert (found["early_escalations"], found["health_sent_on_red"]) == (1, 1)


def test_an_escalation_with_no_fixer_since_the_clean_deploy_is_early():
    """13c0436d: the fixers of an earlier red were counted against a new one."""
    earlier = [waited(at(hour), DEPLOY_SENT) for hour in (5, 6)]
    history = [*earlier, ran(at(10)), ran(at(12)), ran(at(18))]
    found = span.readings(said(clean(at(17)), history, [escalated(at(12.05))]))
    assert found["early_escalations"] == 1


def test_two_fixers_since_the_clean_deploy_may_escalate():
    history = [*ONE_FIXER, waited(at(14), DEPLOY_SENT), ran(at(16))]
    found = span.readings(said(RED_AGAIN, history, [escalated(at(16.05))]))
    assert found["early_escalations"] == 0


def test_passes_after_an_escalation_are_not_taken_for_a_clean_deploy():
    """The pass stops naming a red it gave up on, which is not the red clearing."""
    history = [*ONE_FIXER, waited(at(14), DEPLOY_SENT), ran(at(16)), ran(at(17)), ran(at(18))]
    events = [escalated(at(16.05)), escalated(at(18.05))]
    assert span.readings(said(RED_AGAIN, history, events))["early_escalations"] == 0


def test_what_came_before_the_merge_or_the_kept_history_is_not_counted():
    before = [escalated(at(4.1, 23))]
    record = clean(at(9.5))
    assert span.readings(said(record, [ran(at(4, 23))], before))["early_escalations"] == 0
    trimmed = said(red(at(13), at(1)), [waited(at(12)), ran(at(13))], [escalated(at(13.05))])
    assert span.readings(trimmed)["early_escalations"] == 0, "its fixers may be trimmed away"


def test_a_health_fixer_counts_only_while_the_deploy_is_red():
    history = [ran(at(10), HEALTH_SENT), waited(at(12)), ran(at(16), HEALTH_SENT)]
    assert span.readings(said(clean(at(15)), history))["health_sent_on_red"] == 0


def test_a_health_fixer_sent_by_the_pass_that_escalated_the_deploy_counts():
    """ea818e7b: the pass that gives up on the deploy does not name it as waiting."""
    history = [*ONE_FIXER, ran(at(14), HEALTH_SENT), ran(at(18))]
    found = span.readings(said(clean(at(17)), history, [escalated(at(14.05))]))
    assert found["health_sent_on_red"] == 1


def test_a_retry_of_the_red_deploy_does_not_forget_a_health_fixer_sent_before_it():
    history = [
        *ONE_FIXER,
        waited(at(14), DEPLOY_SENT),
        ran(at(15)),
        ran(at(16), HEALTH_SENT),
    ]
    found = span.readings(said(red(at(17), at(9.5)), history, [escalated(at(15.05))]))
    assert found["health_sent_on_red"] == 1


@pytest.mark.parametrize(
    "output",
    [
        "",
        f"\n{span.SEPARATOR}\n\n{span.SEPARATOR}\n",
        said(RED_AGAIN, []),
        said(RED_AGAIN, ONE_FIXER).replace(span.FINDING, ""),
        said(RED_AGAIN, ONE_FIXER).replace('"status"', "status"),
    ],
    ids=["nothing", "three empty files", "no history", "no findings", "no record"],
)
def test_a_file_that_was_not_read_is_not_an_answer(output):
    assert span.readings(output) == span.NOTHING


def test_the_names_it_looks_for_are_the_ones_the_pass_writes():
    for workflow, name in (
        (fix_plan.DEPLOY, DEPLOY_SENT),
        (fix_plan.RUNTIME_HEALTH, HEALTH_SENT),
    ):
        red_here = fix_plan.Failure(
            kind=fix_plan.LOCAL,
            project="pathswitch",
            number=0,
            title="",
            url="",
            base="main",
            workflow=workflow,
        )
        assert name == f"pathswitch {fix_plan.name_of(red_here)} -- {fix_plan.DISPATCH}"
    assert fix_ledger.ATTEMPTS == span.ATTEMPTS


def test_the_keys_it_reads_are_the_ones_the_pass_writes():
    now = _dt.datetime(2026, 12, 24, tzinfo=_dt.UTC)
    account = fix_cycle.Account("dispatch", fix_cycle.Harness(True, ()))
    assert {"when", *span.NAMED_IN} <= set(json.loads(fix_cycle.history_line(account, now)))


def test_the_remote_line_reads_the_three_files_in_the_order_they_are_parsed():
    line = span.remote_command()
    shard = f"{harness_events.LEDGER_STEM}-{span.HOST}.log"
    assert line.index("result.json") < line.index("history.jsonl") < line.index(shard)
    assert line.count("echo ==8^<==") == 2


def test_the_check_waits_for_its_case_and_fails_on_either_miss():
    check = ac.parse(CHECK.stem, CHECK.read_text(encoding="utf-8"))
    assert not check.problems and check.case == "fixers_after_clean"

    def judge(**changed: int) -> ac.Measurement:
        values = {**span.NOTHING, "reached": 1, "cleared": 1, "fixers_after_clean": 1, **changed}
        return ac.judge(check, {name: float(value) for name, value in values.items()})

    assert judge().passed
    assert judge(fixers_after_clean=0).waiting
    unread = judge(reached=0, cleared=0, fixers_after_clean=0)
    for miss in (unread, judge(early_escalations=1), judge(health_sent_on_red=1)):
        assert not miss.passed and not miss.waiting


def test_a_pc_that_is_off_leaves_the_check_unmeasured(tmp_path):
    """Its zeros were judged as "WAITING, but nothing was read" on 2026-12-27."""
    check = ac.parse(CHECK.stem, CHECK.read_text(encoding="utf-8"))
    ran_lines = []

    def off(line, _timeout, **_kwargs):
        ran_lines.append(line)
        said = "ssh: connect to host 100.100.229.119 port 22: Connection timed out"
        return subprocess.CompletedProcess(line, 255, "", said)

    result = ac.measure(check, tmp_path, tmp_path / "work", off)
    assert result.unreached and not result.passed and not result.waiting
    assert len(ran_lines) == 1 and span.HOST in ran_lines[0], "the script never ran"


@pytest.mark.parametrize(
    ("done", "opened"),
    [
        ("dispatch", True),
        ("dispatch at effort high", True),
        ("dispatch (claim failed open: no answer -- from origin)", True),
        ("dispatch at effort high (unclaimed: login refused)", True),
        ("FAILED to dispatch", False),
        ("rerun", False),
    ],
)
def test_a_sent_line_counts_whatever_note_follows_it(done, opened):
    """`fix_send` appends the effort and the claim's note; only a bare line was counted."""
    noted = [ran(at(10)), waited(at(12), f"{span.DEPLOY} -- {done}")]
    assert span.readings(said(RED_AGAIN, noted))["fixers_after_clean"] == int(opened)
    health = [*ONE_FIXER, waited(at(14), f"{span.HEALTH} -- {done}")]
    assert span.readings(said(RED_AGAIN, health))["health_sent_on_red"] == int(opened)


def test_one_fixer_sent_at_two_reds_counts_for_each():
    both = span.Pass(_dt.datetime.now(_dt.UTC), span.RED, (f"{span.DEPLOY}, {HEALTH_SENT}",))
    assert both.sent_at(span.DEPLOY) and both.sent_at(span.HEALTH)
    assert not both.sent_at("pathswitch origin/main")
