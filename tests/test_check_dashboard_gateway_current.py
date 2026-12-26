"""checks/dashboard_gateway_current.py: the measure robo QA wrote when devkit #1314 failed."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import acceptance as ac
import pytest
from support import load_script

measure = load_script("checks/dashboard_gateway_current.py")

CHECK = Path(__file__).resolve().parents[1] / ac.CHECKS_DIR / "dashboard-gateway-current.toml"
# A fixed time, handed to `main` as its clock: against the real one, a reading grew by however
# long the suite took to get here (3.39 h for 3 h, half an hour into a Medium Tier run).
NOW = dt.datetime(2026, 1, 15, 12, tzinfo=dt.UTC).astimezone()


def ago(hours: float) -> dt.datetime:
    return NOW - dt.timedelta(hours=hours)


def by_name(old: str, new: str) -> bool:
    """A commit's first letter stands for the gateway code it holds."""
    return old[0] != new[0]


def test_moves_read_the_reflog_oldest_first():
    log = "HEAD@{2026-12-25T21:46:00-05:00} bbb\nHEAD@{2026-12-25T21:00:00-05:00} aaa\nnoise\n"
    assert [sha for _stamp, sha in measure.moves(log)] == ["aaa", "bbb"]


@pytest.mark.parametrize(
    ("history", "expected"),
    [
        ([(9, "a1")], None),
        ([(9, "a1"), (3, "a2")], None),  # a merge that changed none of its files
        ([(9, "a1"), (4, "a2"), (3, "b1"), (1, "b2")], 3),  # from the first that did
        ([(9, "a1"), (3, "b1"), (1, "a2")], None),  # and back again
        ([(3, "a1"), (1, "b1")], 1),  # a reflog that starts after the gateway did
        ([], None),
    ],
)
def test_the_code_is_replaced_from_the_first_move_that_changed_it(history, expected):
    moves = [(ago(hours), sha) for hours, sha in history]
    found = measure.replaced_at(moves, ago(5), by_name)
    assert found == (None if expected is None else ago(expected))


def test_a_gateway_nobody_recorded_is_not_running(tmp_path):
    assert measure.started_at(tmp_path) is None


@pytest.mark.parametrize(("installed", "hours"), [(None, 3), (1, 1)])
def test_the_numbers_it_prints_are_the_ones_the_check_bounds(monkeypatch, capsys, installed, hours):
    since = "" if installed is None else ago(installed).isoformat()
    log = "\n".join(
        f"HEAD@{{{ago(when).isoformat()}}} {sha}" for when, sha in ((3, "b1"), (9, "a1"))
    )

    def said(argv, _cwd):
        return log if argv[1] == "reflog" else "scripts/dashboards.py" * by_name(argv[3], argv[4])

    monkeypatch.setenv("DEVKIT_ACCEPTANCE_SINCE", since)
    monkeypatch.setattr(measure, "started_at", lambda _checkout: ago(5))
    monkeypatch.setattr(measure, "said_by", said)
    assert measure.main(["x", str(CHECK.parents[1])], lambda: NOW) == 0
    printed = ac.readings(capsys.readouterr().out)
    assert printed["gateways_running"] == 1
    assert printed["hours_on_replaced_code"] == hours
    check = ac.parse(CHECK.stem, CHECK.read_text(encoding="utf-8"))
    assert {bound.name for bound in check.bounds} == set(printed)


def test_no_gateway_is_said_as_none_running(monkeypatch, capsys):
    monkeypatch.setattr(measure, "started_at", lambda _checkout: None)
    assert measure.main(["x", "checkout"]) == 0
    assert ac.readings(capsys.readouterr().out)["gateways_running"] == 0
