"""checks/session_scratch_tasks.py: the measure robo QA wrote when devkit #1404 failed.

The probe itself needs Task Scheduler, so what runs here is each part of it."""

from __future__ import annotations

import csv
import datetime as dt
import io
import sys
from pathlib import Path

import pytest
from support import load_script

probe = load_script("checks/session_scratch_tasks.py")
schtasks = load_script("scripts/devkit_schtasks.py")

NOW = dt.datetime(2026, 12, 28, 12, 0, 5)


def test_a_live_task_runs_only_its_sessions_files_and_the_rest_were_left_behind():
    jobs = Path("scratch", ".claude", "jobs")
    planned = probe.plans(jobs)
    live = {name for name, (is_live, _) in planned.items() if is_live}
    assert live == {f"{probe.LIVE}-one", f"{probe.LIVE}-two"} and len(planned) == 7
    assert all(jobs / probe.LIVE in path.parents for name in live for path in planned[name][1])
    assert [jobs in path.parents for path in planned["mixed"][1]] == [True, False]
    assert len(set(planned[f"{probe.LIVE}-two"][1])) == 2


def test_only_the_live_and_the_old_session_have_a_folder(tmp_path):
    now = 1_800_000_000
    probe.lay_out(tmp_path, now)
    heard = {path.parent.name: path.stat().st_mtime for path in tmp_path.glob("*/state.json")}
    assert heard == {probe.LIVE: now, probe.OLD: now - probe.TWO_DAYS}


def test_the_document_holds_every_command_and_never_fires_now():
    text = probe.document([Path("a & b.py"), Path("c.py")], NOW, "probe")
    assert schtasks.task_commands(text) == [
        f'{sys.executable} "a & b.py"',
        f'{sys.executable} "c.py"',
    ]
    assert "<StartBoundary>2026-12-28T13:00:05<" in text
    assert "<EndBoundary>2026-12-28T13:01:05<" in text and "DeleteExpiredTaskAfter" in text


def test_the_probes_author_is_printed_as_none():
    rows = list(csv.reader(io.StringIO(probe.authorless('"\\a","me"\n"\\b","devkit"\n', "me"))))
    assert rows == [["\\a", "N/A"], ["\\b", "devkit"]]


def test_the_report_counts_a_live_task_named_and_a_left_one_missed():
    tasks = {"live-1": True, "live-2": True, "left-1": False, "left-2": False}
    assert probe.tally(tasks, ["live-2", "left-1", "another"]) == (
        "live_tasks = 2\nlive_tasks_unowned = 1\nleft_tasks = 2\nleft_tasks_not_named = 1"
    )


def test_a_refused_schtasks_call_ends_the_probe_with_what_it_said(monkeypatch):
    refused = probe.subprocess.CompletedProcess([], 1, "", "ERROR: Access is denied.\n")
    monkeypatch.setattr(probe.subprocess, "run", lambda *_a, **_k: refused)
    with pytest.raises(SystemExit, match="/Create exited 1: ERROR: Access is denied"):
        probe.schtasks("/Create")
