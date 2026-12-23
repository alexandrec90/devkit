"""`scripts/fix_budget.py`: whether a dispatch goes now, and escalation instead of a dead end.

Carried over from `test_fix_cycle.py`'s caps, with the one change that is the point of
the module: nothing here answers "needs a human". Where the old caps stopped, `budget`
files a finding the devkit session takes over, or backs off.
"""

from __future__ import annotations

import datetime as _dt
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import fix_budget
import fix_findings
import fix_ledger
import fix_plan

NOW = _dt.datetime(2026, 9, 19, 9, 0, tzinfo=_dt.UTC)


def failure(**fields) -> fix_plan.Failure:
    base: dict[str, Any] = {
        "kind": fix_plan.PR,
        "project": "carameli",
        "number": 412,
        "title": "T",
        "url": "u",
        "head": "agent/x-0919",
        "base": "main",
        "sha": "abc",
        "reason": "1 check failing",
        "signature": ("tests/test_x.py::t",),
    }
    base.update(fields)
    return fix_plan.Failure(**base)


def decision(action, *failures) -> fix_plan.Decision:
    return fix_plan.Decision(action, "n", tuple(failures))


def ledger_after(*sent: fix_plan.Decision, when: _dt.datetime = NOW) -> dict[str, dict]:
    """The ledger `fix-pass.send_all` leaves after dispatching each of `sent` once."""
    return {
        fix_ledger.decision_key(d): {
            "when": when.isoformat(),
            "what": "n",
            "sent": 1,
            "problem": fix_ledger.problem_key(d),
        }
        for d in sent
    }


def go(verdict: fix_budget.Budget) -> bool:
    return verdict.go and verdict.finding is None


# --- the counting ------------------------------------------------------------------------


def test_a_decision_is_blind_when_no_failure_under_it_names_anything():
    assert fix_budget.is_blind(decision(fix_plan.DISPATCH, failure(signature=())))
    assert fix_budget.is_blind(decision(fix_plan.RESOLVE, failure(signature=(fix_plan.CONFLICT,))))
    assert not fix_budget.is_blind(decision(fix_plan.DISPATCH, failure()))
    mixed = decision(fix_plan.UPSTREAM, failure(signature=()), failure(number=2))
    assert not fix_budget.is_blind(mixed), "one failure with evidence is enough to start from"


# --- no daily caps ----------------------------------------------------


# --- the ladder ---------------------------------------------------------------------------


def test_the_same_failure_after_two_fixers_is_escalated_at_any_commit():
    """The retry is for a fix that did not take; a third fixer at the same failure is
    the loop. It used to read "needs a human"; it is now the devkit session's, filed
    with the problem as its key so the answer can be read back."""
    first = decision(fix_plan.DISPATCH, failure(sha="a1"))
    second = decision(fix_plan.DISPATCH, failure(sha="b2"))
    third = decision(fix_plan.DISPATCH, failure(sha="c3"))
    assert go(fix_budget.budget(second, ledger_after(first), NOW))
    verdict = fix_budget.budget(third, ledger_after(first, second), NOW)
    assert not verdict.go and "2 fixer session(s) left it red and unchanged" in verdict.why
    assert verdict.finding is not None
    assert verdict.finding.kind == "fixers-exhausted"
    assert verdict.finding.key == fix_ledger.problem_key(third)
    assert "carameli #412" in verdict.finding.detail and "needs a human" not in verdict.why


def _health(sha: str, tip: str) -> fix_plan.Decision:
    return decision(
        fix_plan.DISPATCH,
        failure(
            kind=fix_plan.LOCAL,
            project="tvshell",
            number=0,
            head="",
            sha=sha,
            tip=tip,
            workflow=fix_plan.RUNTIME_HEALTH,
            signature=("tvshell::health::error::helper/106d0b8bf4",),
        ),
    )


def test_a_spent_health_red_read_before_the_tip_waits_for_its_judgment_unescalated():
    """tvshell #94 merged at 02:14 on 2026-12-11 and deployed at 02:34; a pass planned
    between the two filed fixers-exhausted at 02:35 against the red read before the merge
    (a3f804f7). The second fixer's fix had not been through a health run."""
    sent = ledger_after(_health("a1", "a1"), _health("b2", "b2"))
    verdict = fix_budget.budget(_health("b2", "c3"), sent, NOW)
    assert not verdict.go and verdict.finding is None
    assert "c3" in verdict.why and "judges the last fixer's fix" in verdict.why


def test_a_spent_health_red_read_at_the_tip_is_escalated():
    """Judged at the tip after the fix's deploy, and still red: the fixers are spent."""
    sent = ledger_after(_health("a1", "a1"), _health("b2", "b2"))
    for sha, tip in (("c3", "c3"), ("d4", "")):
        verdict = fix_budget.budget(_health(sha, tip), sent, NOW)
        assert verdict.finding is not None and verdict.finding.kind == "fixers-exhausted"


def test_spent_escalates_a_spent_problem_unless_its_health_red_is_unjudged():
    spent = fix_budget.spent(_health("b2", "c3"), {}, NOW, 2, 2)
    assert not spent.go and spent.finding is None
    escalated = fix_budget.spent(_health("c3", "c3"), {}, NOW, 2, 2)
    assert escalated.finding is not None and "2 fixer session(s)" in escalated.why


def test_only_a_runtime_health_red_waits_on_its_tip_when_spent():
    """A test tier's stale red is the plan's hold (`is_stale_local`), not the budget's."""
    stale = decision(fix_plan.DISPATCH, failure(sha="b2", tip="c3"))
    assert fix_budget.unjudged_health(stale) == ""
    assert fix_budget.unjudged_health(decision(fix_plan.DISPATCH)) == ""


def test_an_escalated_problem_waits_while_open_and_starts_over_once_resolved():
    first = decision(fix_plan.DISPATCH, failure(sha="a1"))
    second = decision(fix_plan.DISPATCH, failure(sha="b2"))
    third = decision(fix_plan.DISPATCH, failure(sha="c3"))
    ledger = ledger_after(first, second)
    waiting = fix_budget.budget(third, ledger, NOW, fix_findings.Escalation(True, ""))
    assert not waiting.go and waiting.finding is None, "filed once, then waited on"
    assert waiting.why.startswith("escalated")
    resolved = (NOW + _dt.timedelta(hours=1)).isoformat()
    assert go(fix_budget.budget(third, ledger, NOW, fix_findings.Escalation(False, resolved)))


def _medium(*signature: str, project: str = "carameli") -> fix_plan.Decision:
    return decision(
        fix_plan.DISPATCH,
        failure(
            kind=fix_plan.LOCAL,
            project=project,
            number=0,
            head="",
            workflow=fix_plan.MEDIUM_TIER,
            signature=signature,
        ),
    )


def test_one_medium_tier_session_per_project_at_a_time():
    """The key digests the signature, so `{x}` then `{x, flaky}` is a new problem, and a
    second session would go at once while the first still works."""
    ledger = ledger_after(_medium("tests/a.py::x"))
    wider = _medium("tests/a.py::x", "tests/b.py::flaky")
    verdict = fix_budget.budget(wider, ledger, NOW)
    assert not verdict.go
    assert verdict.finding is None
    assert "medium tier session" in verdict.why


def test_another_project_s_medium_session_holds_nobody():
    ledger = ledger_after(_medium("tests/a.py::x"))
    assert go(fix_budget.budget(_medium("tests/a.py::y", project="homelab"), ledger, NOW))


def test_a_medium_session_that_died_or_went_quiet_is_not_open():
    first = _medium("tests/a.py::x")
    wider = _medium("tests/a.py::x", "tests/b.py::flaky")
    ledger = ledger_after(first)
    ledger[fix_ledger.decision_key(first)]["dead"] = "never started"
    assert go(fix_budget.budget(wider, ledger, NOW))
    later = NOW + fix_ledger.RESEND_AFTER
    assert go(fix_budget.budget(wider, ledger_after(first), later))


def test_a_local_e2e_session_is_not_a_medium_tier_one():
    e2e = decision(
        fix_plan.DISPATCH,
        failure(
            kind=fix_plan.LOCAL, number=0, head="", workflow="Local E2E", signature=("t::e2e",)
        ),
    )
    assert go(fix_budget.budget(_medium("tests/a.py::x"), ledger_after(e2e), NOW))


def test_a_changed_failure_is_progress_and_goes():
    first = decision(
        fix_plan.DISPATCH, failure(sha="a1", signature=("tests/a.py::t", "tests/b.py::t"))
    )
    second = decision(
        fix_plan.DISPATCH, failure(sha="b2", signature=("tests/a.py::t", "tests/b.py::t"))
    )
    narrower = decision(fix_plan.DISPATCH, failure(sha="c3", signature=("tests/b.py::t",)))
    assert go(fix_budget.budget(narrower, ledger_after(first, second), NOW))


def _master(sha: str, green_at: str = "", signature=("Lint / Lint",)) -> fix_plan.Decision:
    red = failure(
        kind=fix_plan.BRANCH,
        number=0,
        head="",
        base="master",
        sha=sha,
        reason="",
        signature=signature,
        green_at=green_at,
    )
    return decision(fix_plan.DISPATCH, red)


def test_a_default_branch_that_passed_since_its_fixers_is_a_new_problem():
    """430656bd: carameli master's pip-audit `Lint / Lint` on 2026-10-22 was escalated
    fixers-exhausted with no fixer sent at it -- its two attempts were spent on 09-29
    and 10-06 at other lint failures, and master had passed on 10-19 in between."""
    first = _master("c9a75cce")
    second = _master("6a53eac3")
    ledger = ledger_after(first, second, when=NOW - _dt.timedelta(days=16))
    passed = (NOW - _dt.timedelta(days=3)).isoformat()
    assert go(fix_budget.budget(_master("65a79584", green_at=passed), ledger, NOW))
    still = fix_budget.budget(_master("65a79584"), ledger, NOW)
    assert still.finding and still.finding.kind == "fixers-exhausted", "never passed: the loop"
    before = (NOW - _dt.timedelta(days=20)).isoformat()
    assert not fix_budget.budget(_master("65a79584", green_at=before), ledger, NOW).go


def test_a_blind_default_branch_after_a_pass_gets_its_one_session_again():
    """a0fb253d: the 10-05 runner outage spent `branch:carameli:0:e3b0c44298fc:dispatch`'s
    one blind attempt for the life of the ledger, though master passed on 10-06."""
    ledger = ledger_after(_master("6a53eac3", signature=()), when=NOW - _dt.timedelta(days=17))
    passed = (NOW - _dt.timedelta(days=16)).isoformat()
    assert go(fix_budget.budget(_master("65a79584", passed, signature=()), ledger, NOW))


def test_the_ledger_counts_after_the_later_of_a_resolution_and_a_pass():
    resolved = "2026-10-20T00:00:00+00:00"
    escalated = fix_findings.Escalation(False, resolved)
    assert fix_budget.since_for(_master("a"), escalated) == resolved
    later = "2026-10-21T08:00:00Z"
    assert fix_budget.since_for(_master("a", green_at=later), escalated) == later
    earlier = "2026-10-19T13:01:11Z"
    assert fix_budget.since_for(_master("a", green_at=earlier), escalated) == resolved
    assert fix_budget.since_for(_master("a"), fix_findings.NOT_ESCALATED) == ""


def test_legacy_entries_count_against_their_problem():
    """Entries written before `problem` was kept are derived from their key."""
    first = decision(fix_plan.DISPATCH, failure(sha="a1"))
    second = decision(fix_plan.DISPATCH, failure(sha="b2"))
    legacy = {
        fix_ledger.decision_key(d): {"when": NOW.isoformat(), "what": "n"} for d in (first, second)
    }
    assert not fix_budget.budget(decision(fix_plan.DISPATCH, failure(sha="c3")), legacy, NOW).go


def test_a_blind_problem_gets_one_session_and_is_escalated_as_an_evidence_defect():
    """A session sent at "no artifact and no failed step named" is pure discovery. The
    second one is not a retry but a defect in reading the gate, and is filed as that."""
    blind = decision(fix_plan.DISPATCH, failure(sha="a1", signature=()))
    ledger = ledger_after(blind)
    verdict = fix_budget.budget(
        decision(fix_plan.DISPATCH, failure(sha="b2", signature=())), ledger, NOW
    )
    assert not verdict.go and verdict.finding and verdict.finding.kind == "blind-evidence"
    assert go(fix_budget.budget(decision(fix_plan.DISPATCH, failure()), ledger, NOW))


def test_a_blocked_report_is_escalated_rather_than_parked():
    one = decision(fix_plan.DISPATCH, failure())
    ledger = ledger_after(one)
    ledger[fix_ledger.decision_key(one)]["blocked"] = "the fixture needs a database"
    verdict = fix_budget.budget(one, ledger, NOW + _dt.timedelta(days=30))
    assert not verdict.go and verdict.finding and verdict.finding.kind == "fixer-blocked"
    assert "the fixture needs a database" in verdict.finding.detail
    resolved = (NOW + _dt.timedelta(hours=1)).isoformat()
    after = fix_budget.budget(
        one, ledger, NOW + _dt.timedelta(days=30), fix_findings.Escalation(False, resolved)
    )
    assert go(after), "once the devkit session resolved it, the block is history"


def test_a_fix_waiting_on_an_open_pr_holds_unescalated_until_that_pr_closes():
    """f7c4e5db: ibkr_trader #116 needed data-lake #66 merged. Escalating that reached a
    devkit session that could not merge it either, and resolving it sent the next fixer
    at the same wall."""
    one = decision(fix_plan.DISPATCH, failure())
    ledger = ledger_after(one)
    ledger[fix_ledger.decision_key(one)]["waits"] = "https://github.com/o/r/pull/66"
    later = NOW + _dt.timedelta(days=2)
    for state in ("OPEN", ""):
        verdict = fix_budget.budget(one, ledger, later, pr_state=lambda url, s=state: s)
        assert not verdict.go and verdict.finding is None, state
        assert "waits on https://github.com/o/r/pull/66" in verdict.why
    assert not fix_budget.budget(one, ledger, later).go, "unread by default: it waits"
    for state in fix_budget.SETTLED:
        assert go(fix_budget.budget(one, ledger, later, pr_state=lambda url, s=state: s)), state


def test_the_devkit_session_backs_off_at_the_top_of_the_ladder_and_never_stops():
    """Nothing is above the devkit session to escalate to, so it slows down and climbs
    to the top effort rather than stopping: a backlog nobody fixes is the one outcome
    this loop must not settle into."""
    upstream = decision(fix_plan.UPSTREAM, failure(project="devkit"))
    ledger = ledger_after(upstream)
    ledger[fix_ledger.decision_key(upstream)]["sent"] = fix_ledger.ATTEMPTS
    # The same problem at a new commit: not "already dispatched", so the ladder decides.
    again = decision(fix_plan.UPSTREAM, failure(project="devkit", sha="new"))
    soon = fix_budget.budget(again, ledger, NOW + _dt.timedelta(minutes=30))
    assert not soon.go and soon.why.startswith("backing off") and soon.finding is None
    due = fix_budget.budget(again, ledger, NOW + fix_budget.BACKOFF[0])
    assert due.go and due.effort == fix_budget.TOP_EFFORT
    ledger[fix_ledger.decision_key(upstream)]["sent"] = fix_ledger.ATTEMPTS + 10
    far = fix_budget.budget(again, ledger, NOW + fix_budget.BACKOFF[-1])
    assert far.go, "the longest wait is a cap, not an end"
    assert fix_budget.BACKOFF[-1] <= _dt.timedelta(hours=8), "hours, not days"


# --- conflicts ----------------------------------------------------------------------------


def _conflict(sha: str) -> fix_plan.Decision:
    return decision(
        fix_plan.RESOLVE,
        failure(project="devkit", number=390, sha=sha, signature=(fix_plan.CONFLICT,)),
    )


def test_a_conflict_whose_head_did_not_move_is_escalated_after_its_one_blind_slot():
    ledger = ledger_after(_conflict("143b"))
    verdict = fix_budget.budget(_conflict("143b"), ledger, NOW + fix_ledger.RESEND_AFTER)
    assert not verdict.go and verdict.finding and verdict.finding.kind == "blind-evidence"


def test_no_daily_count_stops_a_problem_that_has_budget_left():
    """The daily fuses are gone: two dead launches once spent a target's four and held
    a 21-item backlog for a day. Fifty sessions today elsewhere do not stop a new one."""
    today = NOW.isoformat()
    busy = {f"pr:carameli:{i}:s:d{i}": {"when": today, "what": "n"} for i in range(50)}
    assert go(fix_budget.budget(decision(fix_plan.DISPATCH, failure(number=412)), busy, NOW))
    assert not hasattr(fix_budget, "PER_DAY") and not hasattr(fix_budget, "PER_TARGET_PER_DAY")


def test_an_update_goes_once_per_head():
    update = decision(fix_plan.UPDATE, failure(number=99, behind=True))
    assert go(fix_budget.budget(update, {}, NOW))
    again = fix_budget.budget(update, ledger_after(update), NOW)
    assert not again.go and again.why.startswith("already dispatched at")


def test_a_rerun_goes_once_per_tip_and_never_counts_against_the_fixers():
    nightly = {"kind": fix_plan.NIGHTLY, "number": 69, "sha": "old", "rerun_file": "n.yml"}
    rerun = decision(fix_plan.RERUN, failure(**nightly, tip="tip1"))
    assert go(fix_budget.budget(rerun, {}, NOW))
    ledger = ledger_after(rerun)
    again = fix_budget.budget(rerun, ledger, NOW)
    assert not again.go and again.why.startswith("already dispatched at")
    assert go(
        fix_budget.budget(decision(fix_plan.RERUN, failure(**nightly, tip="tip2")), ledger, NOW)
    )
    fixer = decision(fix_plan.DISPATCH, failure(**nightly, tip="tip1"))
    assert fix_ledger.attempts(fixer, ledger, "") == 0


def test_a_conflict_back_at_a_new_head_gets_its_resolver_again_however_often():
    """devkit #390: the resolver pushed its merge, main moved within the hour, and the
    new conflict read "needs a human". The head moving is what shows the one before took,
    so each new head gets a resolver -- there is no daily count to run out."""
    shas = [f"{i}a5" for i in range(6)]
    ledger = ledger_after(_conflict(shas[0]))
    for sha in shas[1:]:
        assert go(fix_budget.budget(_conflict(sha), ledger, NOW))
        ledger.update(ledger_after(_conflict(sha)))


def _dependabot(project: str = "ibkr_trader", alert: str = "urllib3") -> fix_plan.Decision:
    found = failure(
        kind=fix_plan.DEPENDABOT,
        project=project,
        number=0,
        head="",
        sha="",
        signature=(f"{fix_plan.ALERT_ENTRY}{alert} >= 1.0",),
    )
    return decision(fix_plan.DISPATCH, found)


def test_dependabot_sessions_stop_at_the_daily_cap_and_nothing_else_does(tmp_path):
    """Added as an input while the ledger session already went out a dozen times a day:
    an alert backlog can always find one more session to spend, so it has a fuse."""
    path = tmp_path / "dispatch.json"
    sent = [_dependabot("ibkr_trader"), _dependabot("data-lake"), _dependabot("homelab")]
    for n, one in enumerate(sent):
        assert go(fix_budget.budget(one, fix_ledger.read_ledger(path), NOW))
        when = NOW - _dt.timedelta(hours=n)
        key = fix_ledger.decision_key(one)
        fix_ledger.record(path, key, "n", when, source=fix_budget.source(one))
    ledger = fix_ledger.read_ledger(path)
    red_pr = decision(fix_plan.DISPATCH, failure(head="dependabot/uv/urllib3-2.8.0"))
    for third in (_dependabot("social-scraper"), red_pr):
        capped = fix_budget.budget(third, ledger, NOW)
        assert not capped.go and capped.finding is None
        assert capped.why == f"{fix_budget.DAILY_CAPPED}: 3 of 3 sessions sent in the last 24h"
    assert go(fix_budget.budget(decision(fix_plan.DISPATCH, failure()), ledger, NOW))
    folded = decision(fix_plan.UPSTREAM, failure(head="dependabot/uv/x"), failure(project="devkit"))
    assert fix_budget.over_daily_cap(folded, ledger, NOW) == "", "the harness is never held by it"
    tomorrow = NOW + fix_budget.DAY
    assert go(fix_budget.budget(_dependabot("social-scraper"), ledger, tomorrow))


def test_an_old_runtime_never_takes_the_last_session_an_alert_could_need(tmp_path):
    """2026-12-23: twenty projects on an old Python would take every session for a week."""
    path = tmp_path / "dispatch.json"
    for project in ("ibkr_trader", "data-lake"):
        one = _coverage(project)
        assert go(fix_budget.budget(one, fix_ledger.read_ledger(path), NOW))
        key = fix_ledger.decision_key(one)
        fix_ledger.record(path, key, "n", NOW, source=fix_budget.source(one))
    ledger = fix_ledger.read_ledger(path)
    assert not fix_budget.budget(_coverage("roguelike"), ledger, NOW).go
    assert go(fix_budget.budget(_dependabot("roguelike"), ledger, NOW))
    assert fix_budget.COVERAGE_DAILY < fix_budget.DEPENDABOT_DAILY


def _coverage(project: str) -> fix_plan.Decision:
    entry = f"{fix_plan.RUNTIME_ENTRY}python 3.12 -> 3.14"
    found = failure(
        kind=fix_plan.DEPENDABOT, project=project, number=0, head="", sha="", signature=(entry,)
    )
    return decision(fix_plan.DISPATCH, found)


def test_site_held_reads_a_site_back_off_the_hold_budget_writes(tmp_path):
    held = decision(fix_plan.DISPATCH, failure())
    path, key = tmp_path / "dispatch.json", fix_ledger.decision_key(held)
    site = "https://d2runewizard.com/api/x"
    for url, expected in ((site, site), ("https://github.com/o/r/pull/5", "")):
        problem = fix_ledger.problem_key(held)
        fix_ledger.record(path, key, "n", NOW, problem=problem)
        assert fix_ledger.mark_waiting(path, key, url)
        why = fix_budget.budget(held, fix_ledger.read_ledger(path), NOW).why
        assert url in why and fix_budget.site_held(why) == expected
    assert fix_budget.site_held("held for a worker") == fix_budget.site_held(None) == ""


def test_only_a_dependabot_session_is_recorded_under_its_source():
    assert fix_budget.source(_dependabot()) == fix_plan.DEPENDABOT
    assert fix_budget.source(decision(fix_plan.DISPATCH, failure())) == ""
    assert fix_budget.source(decision(fix_plan.UPSTREAM, failure(head="dependabot/x"))) == ""


def test_a_free_update_of_a_dependabot_pr_spends_none_of_the_cap(tmp_path):
    """Supervision 2026-10-11: carameli #446, a Dependabot PR behind its base, was
    updated four times in a day, each stamped under the Dependabot source, and the
    resolver for #440's conflict read "6 of 2 sessions sent" -- the cap spent by
    branch updates that are no session at all."""
    path = tmp_path / "dispatch.json"
    bump = failure(number=446, head="dependabot/npm/vite-7")
    for action in fix_plan.NO_SESSION:
        free = decision(action, bump)
        assert fix_budget.source(free) == ""
        fix_ledger.record(
            path, fix_ledger.decision_key(free), "n", NOW, source=fix_budget.source(free)
        )
    resolver = decision(fix_plan.RESOLVE, failure(number=440, head="dependabot/npm/x"))
    assert fix_budget.over_daily_cap(resolver, fix_ledger.read_ledger(path), NOW) == ""
