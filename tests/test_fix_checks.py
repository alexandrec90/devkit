"""`scripts/fix_checks.py`: a check two fixers could not move is a ledger row until it moves."""

from __future__ import annotations

import datetime as _dt
from dataclasses import replace
from pathlib import Path

import pytest

import acceptance as ac
import fix_checks
import fix_findings
import harness_triage as triage

CHECK = 'request = "x"\nrun = ["true"]\n[measure.gap]\nmax = 1\n'
FAILED_AT = "2026-12-23T00:00:25"


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    """`(devkit checkout, projects root)`, with tv's `levels` check reported on this PC."""
    monkeypatch.setenv(fix_findings.harness_events.HOST_ENV, "some-pc")
    monkeypatch.setattr(ac.socket, "gethostname", lambda: "SOME-PC")
    devkit = tmp_path / "devkit"
    (devkit / "logs").mkdir(parents=True)
    _check(tmp_path, CHECK)
    state = ac.State(
        ac.REPORTED, ac.parse("levels", CHECK).digest, 2, concluded=FAILED_AT, why=ac.MISMEASURED
    )
    ac.save_state("tv", "levels", state, devkit)
    return devkit, tmp_path


def _check(root: Path, text: str) -> None:
    path = root / "tv" / ac.CHECKS_DIR / "levels.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _file(devkit: Path, finding: fix_findings.Finding) -> triage.Item:
    fix_findings.record_all([finding], triage.load(devkit), devkit, code=())
    [item] = triage.open_items(triage.load(devkit))
    return item


def test_a_reported_check_is_filed_for_a_session(fleet):
    """The fleet audit of 2026-12-27: fifteen stood on two PCs, up to thirteen days, with
    no fixer to come and no row saying so."""
    [one] = fix_checks.stuck(*fleet)
    assert one == fix_checks.Stuck("tv", "levels", ac.MISMEASURED, one.looked)
    [found] = fix_checks.findings(*fleet)
    assert (found.kind, found.project) == (fix_checks.KIND, "tv")
    assert found.detail.startswith("on some-pc the acceptance check tv/checks/levels.toml ")
    assert ac.MISMEASURED in found.detail and "logs/acceptance/tv/levels/" in found.detail
    assert triage.PERSON_STEP not in found.detail, "a session's step, not the owner's"
    limit = fix_findings.harness_events.FIELD_LIMITS["detail"]
    assert len(found.headline) < limit, "kept whole, or `retire` could not match it"


@pytest.mark.parametrize("status", [ac.PENDING, ac.CHECKING, ac.FAILED, ac.PASSED, ac.WAITING])
def test_a_check_somebody_has_is_not_stuck(fleet, status):
    devkit, root = fleet
    ac.save_state(
        "tv", "levels", replace(ac.load_state("tv", "levels", devkit), status=status), devkit
    )
    assert fix_checks.stuck(devkit, root) == []


@pytest.mark.parametrize(
    "text",
    [CHECK + "min = 0\n", 'on = "OTHER-PC"\n' + CHECK, None],
    ids=["edited", "moved", "gone"],
)
def test_a_check_edited_moved_or_deleted_since_is_not_stuck(fleet, text):
    devkit, root = fleet
    if text is None:
        (root / "tv" / ac.CHECKS_DIR / "levels.toml").unlink()
    else:
        _check(root, text)
    assert fix_checks.stuck(devkit, root) == []


def test_a_check_moved_to_another_pc_before_it_failed_is_not_stuck_here(fleet):
    devkit, root = fleet
    moved = 'on = "OTHER-PC"\n' + CHECK
    _check(root, moved)
    state = ac.load_state("tv", "levels", devkit)
    ac.save_state("tv", "levels", replace(state, digest=ac.parse("levels", moved).digest), devkit)
    assert fix_checks.stuck(devkit, root) == []


def test_stuck_dates_a_check_by_its_last_look_in_utc(fleet):
    devkit, root = fleet
    utc = lambda stamp: _dt.datetime.fromisoformat(stamp).astimezone(_dt.UTC).isoformat()
    assert fix_checks.stuck(devkit, root)[0].looked == utc(FAILED_AT)
    later = "2026-12-24T00:30:00"
    state = replace(ac.load_state("tv", "levels", devkit), retried=later)
    ac.save_state("tv", "levels", state, devkit)
    assert fix_checks.stuck(devkit, root)[0].looked == utc(later)
    ac.save_state("tv", "levels", replace(state, retried="", concluded=""), devkit)
    assert fix_checks.stuck(devkit, root)[0].looked == "", "ibkr_trader's had no stamp"


def test_a_resolution_holds_until_the_check_is_looked_at_again(fleet):
    devkit, root = fleet
    [found] = fix_checks.findings(devkit, root)
    item = _file(devkit, found)
    triage.resolve([item.id], "rewritten", "agent/x", devkit)
    assert fix_checks.findings(devkit, root) == [], "the rewrite has yet to merge"
    tomorrow = (_dt.datetime.now() + _dt.timedelta(days=1)).isoformat(timespec="seconds")
    state = replace(ac.load_state("tv", "levels", devkit), retried=tomorrow)
    ac.save_state("tv", "levels", state, devkit)
    assert fix_checks.findings(devkit, root) == [found], "looked at since, and still stuck"


def test_retire_closes_the_row_once_the_check_moves_and_no_other_pcs(fleet, monkeypatch):
    devkit, root = fleet
    item = _file(devkit, fix_checks.findings(devkit, root)[0])
    assert fix_checks.retire(devkit, root) == []
    _check(root, CHECK + "min = 0\n")
    monkeypatch.setenv(fix_findings.harness_events.HOST_ENV, "other-pc")
    assert fix_checks.retire(devkit, root) == [], "another PC's row is that PC's to close"
    monkeypatch.setenv(fix_findings.harness_events.HOST_ENV, "some-pc")
    assert fix_checks.retire(devkit, root) == [f"retired [{item.id}] -- {fix_checks.RETIRED}"]
    assert triage.open_items(triage.load(devkit)) == []


def test_a_filed_check_is_named_for_its_claim_and_nothing_else_is(fleet):
    item = _file(fleet[0], fix_checks.findings(*fleet)[0])
    assert fix_checks.claim_named(item.detail) == fix_checks.claim_of("tv", "levels")
    assert fix_checks.claim_of("tv", "levels") != fix_checks.claim_of("tv", "level")
    quoted = f"reported: {item.detail}"
    assert fix_checks.claim_named(quoted) == "", "a row that quotes one is not about it"
    assert fix_checks.claim_named(f"{fix_checks.KIND}: something else") == ""


def test_a_pc_with_no_checks_files_and_retires_nothing(tmp_path):
    assert fix_checks.findings(tmp_path, tmp_path) == []
    assert fix_checks.retire(tmp_path, tmp_path) == []
