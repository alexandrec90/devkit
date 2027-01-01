"""`scripts/machine_jobs.py`: a PC that runs only the jobs coding needs."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import elevated_request
import harness_state
import installers
import machine_jobs as mj
import pytest
import schedule_health

DEVKIT = Path(__file__).resolve().parents[1]


@pytest.fixture
def pc(tmp_path, monkeypatch):
    """A PC of the test's own: its checkout's path, and a writer of its machine file."""
    monkeypatch.setattr(mj, "REPO_ROOT", tmp_path / "devkit")
    monkeypatch.setattr(harness_state, "LEDGER", tmp_path / "ledger.json")

    def write(text: str) -> None:
        (tmp_path / mj.project_registry.MACHINE_FILE_NAME).write_text(text, encoding="utf-8")

    return write


def test_every_job_is_placed_on_exactly_one_list():
    """A new job on neither list would run on a laptop that should not have it."""
    registered = {installers.task_name(path) for path in DEVKIT.glob(installers.INSTALLER_GLOB)}
    jobs = {name for name in registered if name.startswith(schedule_health.PREFIX)}
    # Its installer takes the name from `elevated_request`, so none can be read off it.
    assert jobs | {elevated_request.TASK_NAME} == mj.CODING | mj.OTHER
    assert not mj.CODING & mj.OTHER


@pytest.mark.parametrize(
    ("text", "off"),
    [
        ('{"devkit.jobs": "coding"}', mj.OTHER),
        ('{"devkit.jobs": "all"}', frozenset()),
        ('{"devkit.jobs": "codng"}', frozenset()),
        ('{"devkit.jobs": ["coding"]}', frozenset()),
        ("{}", frozenset()),
        ("not json", frozenset()),
    ],
)
def test_only_the_coding_setting_turns_jobs_off(pc, text, off):
    pc(text)
    assert mj.off_here() == off


def test_a_pc_that_set_nothing_runs_every_job(pc):
    assert mj.off_here() == frozenset()


def test_the_jobs_left_off_are_deliberate_to_every_reader(pc):
    """The installers register them disabled, and the scheduler report and the dashboard
    hold none of them against the PC. A coding job disabled there is still a fault."""
    pc('{"devkit.jobs": "coding"}')
    deliberate = schedule_health.stood_down()
    assert deliberate == mj.OTHER
    jobs = [
        schedule_health.Job(name, enabled=False, last_result=0)
        for name in ("devkit-collectors", "devkit-ship")
    ]
    lines = schedule_health.problems(jobs, deliberate=deliberate)
    assert [line.split(":")[0] for line in lines] == ["devkit-ship"]


def test_a_job_left_off_by_choice_is_never_an_overdue_stand_down(pc, tmp_path):
    pc('{"devkit.jobs": "coding"}')
    since = "2026-11-30T00:00:00+00:00"
    names = ["devkit-collectors", "devkit-ship"]
    harness_state.LEDGER.write_text(
        json.dumps({"jobs": names, "since": dict.fromkeys(names, since)}), encoding="utf-8"
    )
    now = dt.datetime(2027, 1, 1, tzinfo=dt.UTC)
    late = schedule_health.stood_down_overdue(now, root=tmp_path / "devkit")
    assert set(late) == {"devkit-ship"}


def test_set_writes_the_choice_and_keeps_the_other_settings(pc, tmp_path, capsys):
    pc('{"devkit.machineRole": "workstation"}')
    assert mj.main(["--set", "coding"]) == mj.EXIT_OK
    said = capsys.readouterr().out
    assert "only what coding needs" in said and "devkit-collectors" in said
    path = tmp_path / mj.project_registry.MACHINE_FILE_NAME
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "devkit.machineRole": "workstation",
        "devkit.jobs": "coding",
    }
    assert mj.main(["--set", "all"]) == mj.EXIT_OK
    assert mj.off_here() == frozenset()


def test_describe_names_both_halves_and_says_when_nothing_is_off():
    said = mj.describe(mj.OTHER, Path("pc.json"))
    on, off = said.split("  off: ")
    assert "devkit-ship" in on and "devkit-release" in off and "pc.json" in off
    assert "all of them" in mj.describe(frozenset(), Path("pc.json"))


def test_a_malformed_machine_file_is_left_as_found(pc, tmp_path, capsys):
    pc("{")
    assert mj.main(["--set", "coding"]) == mj.EXIT_USAGE
    assert "cannot write" in capsys.readouterr().err
    path = tmp_path / mj.project_registry.MACHINE_FILE_NAME
    assert path.read_text(encoding="utf-8") == "{"
