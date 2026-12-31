"""checks/checked_before_merge.py: the measure of whether CI passed before each merge."""

from __future__ import annotations

import datetime as dt
import json
import tomllib
from pathlib import Path

import pytest
from support import load_script

import delivery

probe = load_script("checks/checked_before_merge.py")
ON = dt.datetime(2026, 12, 31, 0, 0, tzinfo=dt.UTC)


def at(minutes: int) -> str:
    return (ON + dt.timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")


def pr(sha: str, merged: int | None, ref: str = "agent/x") -> dict:
    stamp = at(merged) if merged is not None else None
    return {"merged_at": stamp, "updated_at": stamp or at(0), "head": {"ref": ref, "sha": sha}}


def gate(minutes: int, conclusion: str = "success", name: str = probe.GATE) -> dict:
    return {"name": name, "conclusion": conclusion, "updated_at": at(minutes)}


@pytest.mark.parametrize(
    ("merged", "runs", "checked", "unchecked", "slowest"),
    [
        (pr("a", 30), [gate(20)], 1, 0, 10),
        (pr("a", 30), [gate(40)], 0, 1, 0),  # green only after it had merged
        (pr("a", 30), [gate(20, "failure")], 0, 1, 0),
        (pr("a", 30), [gate(20, "skipped"), gate(20, name="Auto-merge")], 0, 1, 0),
        (pr("a", 30), [], 0, 1, 0),
        (pr("a", -5), [], 0, 0, 0),  # merged before the switch
        (pr("a", None), [], 0, 0, 0),  # closed, never merged
        (pr("a", 30, "agent/revert-1234567"), [], 0, 0, 0),
        (pr("a", 30, "release/v1"), [], 0, 0, 0),
    ],
)
def test_a_merge_counts_as_checked_only_when_ci_passed_first(
    merged, runs, checked, unchecked, slowest
):
    found = probe.measure([merged], ON, lambda _sha: runs)
    assert list(found.values()) == [checked, unchecked, slowest]


def test_it_leaves_out_the_branches_delivery_does():
    assert delivery.REVERT_PREFIX in probe.EXEMPT


def test_green_at_is_the_first_pass():
    assert probe.green_at([gate(9), gate(5)]) == probe.when(at(5))
    assert probe.green_at([]) is None


def test_merged_prs_stops_at_the_page_that_predates_the_window(monkeypatch):
    asked = []

    def api(path: str) -> list[dict]:
        asked.append(path)
        return [pr("a", 5)] * 99 + [pr("b", -5)]

    monkeypatch.setattr(probe, "api", api)
    assert len(probe.merged_prs(ON)) == 100 and len(asked) == 1


def test_switched_on_reads_the_oldest_commit_and_none_before_it(monkeypatch):
    monkeypatch.setattr(probe, "run", lambda *_a: f"{at(60)}\n{at(0)}\n")
    assert probe.switched_on() == ON
    monkeypatch.setattr(probe, "run", lambda *_a: "")
    assert probe.switched_on() is None
    assert probe.main() == 1


def test_it_prints_what_the_check_bounds(monkeypatch, capsys):
    now = dt.datetime.now(dt.UTC)
    merged = {**pr("a", 0), "merged_at": now.isoformat(), "updated_at": now.isoformat()}
    answers = {"pulls": [merged], "actions": {"workflow_runs": []}}

    def run(*argv: str) -> str:
        if argv[0] == "git":
            return (now - dt.timedelta(hours=1)).isoformat()
        return json.dumps(answers[argv[2].split("/")[3].split("?")[0]])

    monkeypatch.setattr(probe, "run", run)
    assert probe.main() == 0
    printed = {line.split(" = ")[0] for line in capsys.readouterr().out.splitlines()}
    check = Path(probe.__file__).with_name("checked-before-merge.toml")
    assert printed == set(tomllib.loads(check.read_text(encoding="utf-8"))["measure"])
