"""`scripts/fix_waits.py`: a wait on a site that is down, and the re-run once it is back.

9266f124: d2runewizard.com answered 200 with an empty body, and the fixer that said so
correctly was escalated to a devkit session that could not mend the site either.
"""

from __future__ import annotations

import datetime as _dt
import io
import sys
import urllib.error
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import fix_budget
import fix_findings
import fix_ledger
import fix_plan
import fix_waits

NOW = _dt.datetime(2026, 12, 15, 22, 0, tzinfo=_dt.UTC)
SITE = "https://d2runewizard.com/api/trackers/terror-zone"
PR = "https://github.com/o/r/pull/66"
RED = fix_plan.Failure(
    kind=fix_plan.BRANCH,
    project="d2-trader",
    number=0,
    title="T",
    url="u",
    base="main",
    sha="abc",
    reason="red",
    signature=("tests/test_live_sites.py::test_zone",),
    workflow="PR Gate",
    run_id="49651321270",
)
FIX = fix_plan.Decision(fix_plan.DISPATCH, "n", (RED,))
CLEAR = fix_findings.NOT_ESCALATED


def answering(body: bytes):
    return lambda request, timeout: io.BytesIO(body)


def ledger(tmp_path: Path, url: str = SITE) -> Path:
    """A dispatch ledger holding one fixer sent at `FIX`, which said it waits on `url`."""
    path = tmp_path / "dispatch.json"
    key = fix_ledger.decision_key(FIX)
    fix_ledger.record(path, key, "n", NOW, problem=fix_ledger.problem_key(FIX))
    assert fix_ledger.mark_waiting(path, key, url)
    return path


def up(_url: str) -> str:
    return fix_budget.ANSWERS


def down(_url: str) -> str:
    return fix_waits.NO_ANSWER


def test_a_site_answers_only_with_a_body():
    assert fix_waits.site_state(SITE, answering(b'{"current": "x"}')) == fix_budget.ANSWERS
    assert fix_waits.site_state(SITE, answering(b"")) == fix_waits.NO_ANSWER
    assert fix_waits.site_state(SITE, answering(b" \n")) == fix_waits.NO_ANSWER


@pytest.mark.parametrize("error", [urllib.error.URLError("no route"), TimeoutError()])
def test_a_site_that_cannot_be_read_is_still_down(error):
    def refuse(request, timeout):
        raise error

    assert fix_waits.site_state(SITE, refuse) == fix_waits.NO_ANSWER


def test_a_pr_is_read_by_gh_and_a_site_never_is():
    assert fix_waits.state(PR, lambda url: "OPEN") == "OPEN"
    never = answering(b"x")
    assert fix_waits.state(SITE, lambda url: pytest.fail(url), never) == fix_budget.ANSWERS


def test_an_outage_holds_the_problem_unescalated_then_re_runs_the_red_run_once(tmp_path):
    path = ledger(tmp_path)
    held = fix_ledger.read_ledger(path)
    later = NOW + _dt.timedelta(hours=7)
    assert fix_waits.recovered(FIX, held, CLEAR, down) is FIX
    verdict = fix_budget.budget(FIX, held, later, pr_state=down)
    assert not verdict.go and verdict.finding is None
    assert verdict.why == f"waits on {SITE}: no answer"

    again = fix_waits.recovered(FIX, held, CLEAR, up)
    assert again.action == fix_plan.RERUN and "answers again" in again.note
    assert again.failures[0].lost_runs == (RED.run_id,), "what `rerun_workflow` re-runs"
    assert fix_budget.budget(again, held, later, pr_state=up).go

    key, problem = fix_ledger.decision_key(again), fix_ledger.problem_key(again)
    fix_ledger.record(path, key, "n", later, problem=problem)
    rerun = fix_ledger.read_ledger(path)
    assert fix_waits.recovered(FIX, rerun, CLEAR, up) is FIX, "still red: a fixer's"
    assert fix_budget.budget(FIX, rerun, later, pr_state=up).go


def test_only_a_fixers_wait_on_a_site_with_a_run_to_re_run_becomes_a_re_run(tmp_path):
    waiting = fix_ledger.read_ledger(ledger(tmp_path))
    no_run = replace(FIX, failures=(replace(RED, run_id=""),))
    upstream = replace(FIX, action=fix_plan.UPSTREAM)
    for decision in (no_run, upstream):
        assert fix_waits.recovered(decision, waiting, CLEAR, up) is decision
    assert fix_waits.recovered(FIX, {}, CLEAR, up) is FIX
    escalated = replace(CLEAR, open=True)
    assert fix_waits.recovered(FIX, waiting, escalated, up) is FIX
    on_pr = fix_ledger.read_ledger(ledger(tmp_path, PR))
    assert fix_waits.recovered(FIX, on_pr, CLEAR, up) is FIX, "a merge is not an outage"
