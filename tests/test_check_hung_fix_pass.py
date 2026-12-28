"""checks/hung_fix_pass_reported.py: the measure of a fix pass run ended at its time limit.

The probe itself needs Task Scheduler and takes minutes, so what runs here is each part of it:
the document it registers, and the scratch watchdog run and hung as planned.
"""

from __future__ import annotations

import datetime as dt
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest
from support import REPO_ROOT, load_script

probe = load_script("checks/hung_fix_pass_reported.py")
schtasks = load_script("scripts/devkit_schtasks.py")
installer = load_script("scripts/install-fix-pass-task.py")

NOW = dt.datetime(2026, 12, 28, 12, 0, 5)  # a task's boundary is local time
SCRIPT, ROOT = Path("C:/scratch/devkit/scripts/fix-pass-watchdog.py"), Path("C:/scratch")


def registered(arguments: str = "") -> str:
    given = arguments or installer.pass_arguments(
        Path("C:/code/devkit/scripts/fix-pass-watchdog.py"), Path("C:/code")
    )
    return schtasks.task_xml("C:/py/pythonw.exe", given, schtasks.repeating_trigger(30))


def test_the_scratch_task_is_the_registered_one_scaled_and_pointed_elsewhere():
    text = probe.scratch_document(registered(), SCRIPT, ROOT, NOW)
    task = schtasks.parse_task(text)
    assert task.command == "C:/py/pythonw.exe"
    assert task.arguments == installer.pass_arguments(SCRIPT, ROOT)
    assert "<Interval>PT1M</Interval>" in text
    assert "<ExecutionTimeLimit>PT120S</ExecutionTimeLimit>" in text, "two intervals, as real"
    assert "<MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>" in text
    assert "<StartBoundary>2026-12-28T12:00:05</StartBoundary><EndBoundary>2026-12-28T12:15" in text


def test_a_flag_the_registered_task_lost_is_lost_in_the_scratch_one():
    given = '"C:/code/devkit/scripts/fix-pass-watchdog.py" --root "C:/code"'
    text = probe.scratch_document(registered(given), SCRIPT, ROOT, NOW)
    assert "--scheduled" not in text


@pytest.mark.parametrize("given", ['"C:/other.py" --root "C:/code"', '"C:/fix-pass-watchdog.py"'])
def test_a_registered_task_that_runs_something_else_is_an_error(given):
    with pytest.raises(SystemExit, match="error: 0 matches"):
        probe.scratch_document(registered(given), SCRIPT, ROOT, NOW)


def test_a_registered_task_with_no_time_limit_is_an_error():
    with pytest.raises(SystemExit, match="ExecutionTimeLimit"):
        probe.minutes(registered().replace("PT1H", "PT0S"), "ExecutionTimeLimit")
    with pytest.raises(SystemExit, match="no time limit"):
        probe.scratch_document(registered().replace("PT1H", "PT0H"), SCRIPT, ROOT, NOW)


def _spawn(script: Path, root: Path) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, str(script), "--scheduled", "--root", str(root)],
        stdout=subprocess.DEVNULL,
        creationflags=probe.NO_WINDOW,
    )


def _until(there) -> None:
    give_up = time.monotonic() + 60
    while not there():
        assert time.monotonic() < give_up
        time.sleep(0.05)


def test_the_scratch_watchdog_hangs_where_its_plan_says_and_then_finishes(tmp_path):
    root = tmp_path / "root"
    script = probe.lay_out(REPO_ROOT, root, "scratch-task", ("early", "git", "finish"))
    assert probe.task_name(root / "devkit") == "scratch-task"
    runs = root / "runs"

    def noted() -> bool:
        return any("running" in _json(path) for path in root.glob("*/fix-pass-watchdog.json"))

    early = _spawn(script, root)
    try:
        _until((runs / "00-early.start").exists)
        time.sleep(1)
        assert early.poll() is None and not noted(), "hung before it could note its start"
    finally:
        early.kill()
        early.wait()
    stuck = _spawn(script, root)
    try:
        _until(noted)
        assert stuck.poll() is None and (runs / "01-git.start").exists()
    finally:
        stuck.kill()
        stuck.wait()
    assert probe.finished(root) == 0
    assert _spawn(script, root).wait(timeout=60) == 0
    assert probe.finished(root) == 1 and probe.rows(root) == 0


def _json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:  # read as it was being written
        return {}


def test_a_watchdog_that_names_no_task_is_an_error(tmp_path):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "fix-pass-watchdog.py").write_text("", encoding="utf-8")
    with pytest.raises(SystemExit, match="names no task"):
        probe.task_name(tmp_path)


def test_only_a_hung_pass_on_the_ledger_is_counted(tmp_path):
    logs = tmp_path / "devkit" / "logs"
    logs.mkdir(parents=True)
    assert probe.rows(tmp_path) == 0
    (logs / "harness-events-pc.log").write_text(
        "t fix-pass-finding detail=pass-hung: a run\n"
        "t fix-pass-finding detail=pass-crashed: KeyError\n"
        "t triage-resolved detail=pass-hung: a run\n",
        encoding="utf-8",
    )
    assert probe.rows(tmp_path) == 1


def test_a_row_too_many_on_one_ledger_does_not_hide_one_missing_on_another():
    assert probe.tally([2, 2, 0], [2, 2, 0], [2, 2, 5]) == (4, 4, 9, 0)
    assert probe.tally([2, 2, 0], [3, 1, 0], [2, 2, 5]) == (4, 3, 9, 1)


def test_a_run_ended_as_the_next_starts_is_told_from_one_ended_alone():
    ends = [NOW, NOW + dt.timedelta(minutes=3)]
    assert probe.met(ends, [NOW + dt.timedelta(seconds=1), NOW + dt.timedelta(minutes=4)]) == 1


def test_the_scheduler_s_log_is_read_as_times(monkeypatch):
    asked: list = []
    monkeypatch.setattr(
        probe,
        "run",
        lambda argv: (
            asked.append(argv) or "<TimeCreated SystemTime='2026-12-28T15:03:06.4982657Z'/>"
        ),
    )
    [at] = probe.times("scratch-task", 329)
    assert (at.hour, at.minute, at.utcoffset()) == (15, 3, dt.timedelta(0))
    assert "EventID=329" in asked[0][3] and "'\\scratch-task'" in asked[0][3]


def test_a_command_that_fails_ends_the_probe_with_what_it_said():
    with pytest.raises(SystemExit, match="exited 3: no such task"):
        probe.run([sys.executable, "-c", "import sys; print('no such task'); sys.exit(3)"])


def test_the_report_is_one_named_value_a_line():
    assert probe.report(10, 10, 12, 0) == (
        "runs_ended = 10\nended_runs_reported = 10\nfinished_runs = 12\nfinished_runs_reported = 0"
    )
