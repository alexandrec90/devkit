"""checks/release_inflight_span.py: the measure robo QA deferred devkit #1183 to."""

from __future__ import annotations

import datetime as dt
import json
import subprocess
from pathlib import Path

import acceptance as ac
import job_claims
from support import load_script

span = load_script("checks/release_inflight_span.py")

CHECK = Path(__file__).resolve().parents[1] / ac.CHECKS_DIR / "release-resumes-dead-run.toml"
NOW = dt.datetime(2026, 12, 27, 16, 0, tzinfo=dt.UTC)


def refused(when: str, number: int) -> str:
    said = (
        f"not started -- 2 change(s) v1 cannot deliver; release PR #{number} is already in flight"
    )
    return json.dumps({"when": when, "release": said})


def pr(number: int, created: str, closed: str | None) -> dict:
    branch = f"release/v0.11.{number}"
    return {"number": number, "headRefName": branch, "createdAt": created, "closedAt": closed}


HEALTHY = pr(1, "2026-12-27T10:20:00Z", "2026-12-27T10:25:00Z")
RESUMED = pr(2, "2026-12-27T10:00:00Z", "2026-12-27T11:45:00Z")


def readings(lines: list[str], prs: list[dict]) -> dict[str, int]:
    return span.readings(span.holds(lines), span.outlived(prs, NOW))


def judged(found: dict[str, int]):
    check = ac.parse(CHECK.stem, CHECK.read_text(encoding="utf-8"))
    assert not check.problems and check.case == "inflight_refusals"
    return ac.judge(check, {name: float(value) for name, value in found.items()})


def test_a_refusal_during_a_healthy_release_is_not_the_case():
    """2026-12-27: eleven of these passed the check, and no release run had died."""
    found = readings([refused("2026-12-27T10:22:00+00:00", 1)], [HEALTHY])
    assert found == {"inflight_refusals": 0, "longest_hold_minutes": 0}
    assert judged(found).waiting


def test_a_pr_that_outlived_its_run_and_was_let_go_passes():
    lines = [refused(f"2026-12-27T{at}:00+00:00", 2) for at in ("10:10", "11:20")]
    found = readings(lines, [HEALTHY, RESUMED])
    assert found == {"inflight_refusals": 2, "longest_hold_minutes": 70}
    assert judged(found).passed


def test_the_hold_of_2026_12_19_fails():
    lines = [refused(f"2026-12-27T{at}:00+00:00", 3) for at in ("11:00", "14:22")]
    found = readings(lines, [pr(3, "2026-12-27T10:50:00Z", None)])
    assert found == {"inflight_refusals": 2, "longest_hold_minutes": 202}
    verdict = judged(found)
    assert not verdict.passed and not verdict.waiting


def test_a_long_hold_is_red_even_where_github_lists_no_such_pr():
    lines = [refused(f"2026-12-27T{at}:00+00:00", 4) for at in ("11:00", "14:22")]
    verdict = judged(readings(lines, []))
    assert not verdict.passed and not verdict.waiting


def test_an_open_pr_is_judged_by_its_age_and_other_branches_are_left_out():
    young = pr(5, "2026-12-27T15:00:00Z", None)
    old = pr(6, "2026-12-27T14:00:00Z", None)
    other = {**old, "number": 7, "headRefName": "agent/release-notes"}
    assert span.outlived([young, old, other], NOW) == {6}


def test_a_run_is_taken_for_dead_when_its_claim_would_be():
    assert span.CLAIM_TTL == job_claims.ttl_of(job_claims.RELEASE)


def test_rows_before_the_deploy_or_unreadable_are_not_counted():
    lines = ["not json", "{}", refused("2026-12-19T15:00:00+00:00", 1175)]
    assert span.holds(lines) == {}


def test_main_prints_each_bounded_value(tmp_path, monkeypatch, capsys):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "fix-pass.history.jsonl").write_text(
        refused("2026-12-27T10:10:00+00:00", 2) + "\n", encoding="utf-8"
    )
    asked = []

    def run(argv, **kw):
        asked.append(kw["cwd"])
        return subprocess.CompletedProcess(argv, 0, json.dumps([RESUMED]), "")

    monkeypatch.setattr(span.subprocess, "run", run)
    assert span.main(["span", str(tmp_path)]) == 0
    check = ac.parse(CHECK.stem, CHECK.read_text(encoding="utf-8"))
    said = ac.readings(capsys.readouterr().out)
    assert set(said) == {bound.name for bound in check.bounds}
    assert said["inflight_refusals"] == 1 and asked == [str(tmp_path)]


def test_a_history_or_a_github_that_cannot_be_read_fails_the_run(tmp_path, monkeypatch, capsys):
    assert span.main(["span", str(tmp_path)]) == 1
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "fix-pass.history.jsonl").write_text("", encoding="utf-8")
    monkeypatch.setattr(
        span.subprocess,
        "run",
        lambda argv, **_kw: subprocess.CompletedProcess(argv, 1, "", "API rate limit exceeded"),
    )
    assert span.main(["span", str(tmp_path)]) == 1
    # In gh's own words, which `acceptance.rate_limited` reads.
    assert "API rate limit exceeded" in capsys.readouterr().out
