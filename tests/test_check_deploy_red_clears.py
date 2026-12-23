"""checks/deploy_red_clears_span.py: the measure robo QA deferred devkit #1209 to."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

import acceptance as ac
import fix_ledger
import fix_plan
import harness_events
from support import load_script

span = load_script("checks/deploy_red_clears_span.py")

CHECK = Path(__file__).resolve().parents[1] / ac.CHECKS_DIR / "deploy-red-clears.toml"
PASSED_AT = "2026-12-23T12:00:00+00:00"
RED_AT = "2026-12-24T12:00:00+00:00"


def said(record: dict, history: Sequence[dict] = (), events: Sequence[str] = ()) -> str:
    parts = [json.dumps(record, indent=2), "\n".join(map(json.dumps, history)), "\n".join(events)]
    return f"\n{span.SEPARATOR}\n".join(parts)


def red(last_passed: str = PASSED_AT) -> dict:
    return {"status": "failed", "finished": RED_AT, "last_passed": last_passed}


def sent(name: str, at: str) -> dict:
    return {"when": at, "sent": [name]}


def escalated(at: str) -> str:
    return f"{at}\tevent=fix-pass-finding\t{span.ESCALATED}: 2 fixer session(s) left it red"


def test_a_clean_deploy_since_the_merge_reads_as_cleared():
    found = span.readings(said({"status": "passed", "finished": PASSED_AT}))
    assert found == {**span.NOTHING, "reached": 1, "cleared": 1}


def test_the_red_of_the_day_it_merged_is_not_cleared_yet():
    old = {"status": "failed", "finished": "2026-12-23T04:00:32+00:00"}
    assert span.readings(said(old))["cleared"] == 0


def test_a_clean_deploy_from_before_the_merge_does_not_count():
    assert span.readings(said(red("2026-12-21T12:00:00+00:00")))["cleared"] == 0


def test_a_later_red_still_shows_the_clean_deploy_it_carries():
    assert span.readings(said(red()))["cleared"] == 1


def test_a_missing_record_is_nothing_seen_yet():
    assert span.readings(f"\n{span.SEPARATOR}\n\n{span.SEPARATOR}\n") == {
        **span.NOTHING,
        "reached": 1,
    }


def test_an_escalation_with_one_fixer_since_the_clean_deploy_is_early():
    one = [sent(span.DEPLOY_SENT, "2026-12-24T13:00:00+00:00")]
    before = [sent(span.DEPLOY_SENT, "2026-12-20T13:00:00+00:00")]
    row = [escalated("2026-12-24T14:00:00+00:00")]
    assert span.readings(said(red(), before + one, row))["early_escalations"] == 1


def test_two_fixers_since_the_clean_deploy_may_escalate():
    two = [sent(span.DEPLOY_SENT, f"2026-12-24T{hour}:00:00+00:00") for hour in (13, 15)]
    row = [escalated("2026-12-24T16:00:00+00:00")]
    assert span.readings(said(red(), two, row))["early_escalations"] == 0


def test_an_escalation_from_before_the_clean_deploy_is_not_counted():
    row = [escalated("2026-12-23T04:05:51+00:00")]
    assert span.readings(said(red(), [], row))["early_escalations"] == 0


def test_a_health_fixer_sent_after_the_red_deploy_is_counted():
    history = [
        sent(span.HEALTH_SENT, "2026-12-24T11:00:00+00:00"),
        sent(span.HEALTH_SENT, "2026-12-24T13:00:00+00:00"),
    ]
    assert span.readings(said(red(), history))["health_sent_on_red"] == 1
    clean = {"status": "passed", "finished": RED_AT}
    assert span.readings(said(clean, history))["health_sent_on_red"] == 0


def test_the_names_it_looks_for_are_the_ones_the_pass_writes():
    for workflow, name in (
        (fix_plan.DEPLOY, span.DEPLOY_SENT),
        (fix_plan.RUNTIME_HEALTH, span.HEALTH_SENT),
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


def test_the_remote_line_reads_the_three_files_in_the_order_they_are_parsed():
    line = span.remote_command()
    shard = f"{harness_events.LEDGER_STEM}-{span.HOST}.log"
    assert line.index("result.json") < line.index("history.jsonl") < line.index(shard)
    assert line.count("echo ==8^<==") == 2


def test_the_check_waits_for_the_clean_deploy_and_fails_on_either_miss():
    check = ac.parse(CHECK.stem, CHECK.read_text(encoding="utf-8"))
    assert not check.problems and check.case == "cleared"

    def judge(**changed: int) -> ac.Measurement:
        values = {**span.NOTHING, "reached": 1, "cleared": 1, **changed}
        return ac.judge(check, {name: float(value) for name, value in values.items()})

    assert judge().passed
    assert judge(reached=0, cleared=0).waiting
    for miss in (judge(early_escalations=1), judge(health_sent_on_red=1)):
        assert not miss.passed and not miss.waiting
