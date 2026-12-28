"""`scripts/session_budget.py`: one count over every job that starts a Claude session."""

from __future__ import annotations

import datetime as _dt
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import fix_stall
import session_budget as sb

NOW = _dt.datetime(2026, 12, 28, 21, 0, tzinfo=_dt.UTC)


@pytest.fixture
def devkit(tmp_path: Path) -> Path:
    root = tmp_path / "devkit"
    root.mkdir()
    return root


def spend(root: Path, *sources: str, when: _dt.datetime = NOW) -> None:
    for source in sources:
        sb.record(root, source, "x", when)


def dispatching(root: Path, mode: str) -> None:
    machine = {"devkit.fixPass": mode}
    (root.parent / ".devkit-machine.json").write_text(json.dumps(machine), encoding="utf-8")


def test_a_red_project_may_use_the_whole_day_and_no_more(devkit):
    spend(devkit, *[sb.FIXER] * (sb.DAILY - 1))
    assert sb.over(devkit, sb.FIXER, NOW) == ""
    spend(devkit, sb.FIXER)
    why = sb.over(devkit, sb.FIXER, NOW)
    assert why.startswith(sb.HELD) and f"{sb.DAILY} of {sb.DAILY}" in why


def test_each_other_source_stops_at_its_share(devkit):
    spend(devkit, sb.HARNESS)
    assert "spent for harness" in sb.over(devkit, sb.HARNESS, NOW)
    assert sb.over(devkit, sb.QA, NOW) == ""


def test_everything_but_a_fixer_leaves_room_for_one(devkit):
    spend(devkit, sb.HARNESS, sb.QA, sb.TASK)
    assert "red projects" in sb.over(devkit, sb.QA, NOW)
    assert sb.over(devkit, sb.FIXER, NOW) == ""


def test_the_fleet_audit_is_given_none(devkit):
    assert sb.over(devkit, sb.AUDIT, NOW).startswith(sb.HELD)


def test_the_day_rolls(devkit):
    spend(devkit, *[sb.FIXER] * sb.DAILY, when=NOW - _dt.timedelta(hours=23))
    assert sb.over(devkit, sb.FIXER, NOW)
    assert sb.over(devkit, sb.FIXER, NOW + _dt.timedelta(hours=2)) == ""


def test_a_line_that_cannot_be_read_counts_as_nothing(devkit):
    spend(devkit, sb.QA)
    with (devkit / sb.LOG).open("a", encoding="utf-8") as log:
        log.write('half a li\n{"when": "never", "source": "qa"}\n[]\n')
    assert sb.sent(devkit, NOW) == [sb.QA]


def test_a_log_that_cannot_be_written_is_said_and_not_raised(devkit, capsys):
    (devkit / "logs").write_text("a file where the folder goes", encoding="utf-8")
    sb.record(devkit, sb.QA, "x", NOW)
    assert "not counted" in capsys.readouterr().out


def test_only_the_dispatching_pc_starts_what_any_pc_could(devkit):
    dispatching(devkit, "off")
    assert sb.refusal(devkit, sb.TASK, NOW) == sb.ANOTHER_PC
    dispatching(devkit, "dispatch")
    assert sb.refusal(devkit, sb.TASK, NOW) == ""


def test_another_pc_starts_one_a_day_of_what_only_it_can_run(devkit):
    dispatching(devkit, "off")
    assert sb.refusal(devkit, sb.TASK, NOW, pinned=True) == ""
    spend(devkit, sb.TASK)
    assert sb.held(sb.refusal(devkit, sb.TASK, NOW, pinned=True))


def test_a_send_held_by_the_budget_is_never_filed_as_a_stall(devkit):
    """Filed, it would be one more row about the harness doing what it was told."""
    spend(devkit, *[sb.FIXER] * sb.DAILY)
    assert fix_stall.tracked(sb.over(devkit, sb.FIXER, NOW))


def test_the_command_says_what_is_left(devkit, monkeypatch, capsys):
    monkeypatch.setattr(sb, "REPO_ROOT", devkit)
    sb.record(devkit, sb.QA, "tvshell")
    assert sb.main() == 0
    said = capsys.readouterr().out
    assert f"1 of {sb.DAILY} sessions" in said and "qa: 1 of 2" in said
