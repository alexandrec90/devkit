"""`checks/idle_chrome_ended.py`, on lines the job itself writes."""

from __future__ import annotations

import datetime as dt

from support import load_script

check = load_script("checks/idle_chrome_ended.py")
reap = load_script("scripts/reap-stale.py")

WHEN = dt.datetime(2026, 12, 29, 15, 0)


def pass_over(tmp_path, said, stop=lambda _pid: ""):
    """One real pass over a Chrome judged `said`, its logs under `tmp_path`."""
    row = reap.reap_machine.Process(80, 1, "chrome", "chrome.exe")
    plan = reap.Plan([row], tmp_path, reap.Settings())
    finding = reap.Finding(row, "chrome pid 80", said, said != reap.idle_chrome.UNSEEN)
    report = reap.Pass()
    reap.act(plan, [finding], report, stop, tmp_path / reap.HISTORY, WHEN)
    reap.write_artifact(reap.render(report.lines, report.failures, WHEN, "maintain"), tmp_path)


def measured(tmp_path, capsys):
    assert check.main([str(tmp_path)]) == 0
    return [int(line.split(" = ")[1]) for line in capsys.readouterr().out.splitlines()]


def test_one_the_job_ended_counts_from_the_install_on(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("DEVKIT_ACCEPTANCE_SINCE", raising=False)
    pass_over(tmp_path, f"{reap.idle_chrome.WINDOWLESS}, started 180 min ago")
    assert measured(tmp_path, capsys) == [1, 0]
    monkeypatch.setenv("DEVKIT_ACCEPTANCE_SINCE", "2026-12-29T15:00:01")
    assert measured(tmp_path, capsys) == [0, 0]
    aware = WHEN.astimezone(dt.UTC).isoformat()
    monkeypatch.setenv("DEVKIT_ACCEPTANCE_SINCE", aware)
    assert measured(tmp_path, capsys) == [1, 0]


def test_one_it_could_not_end_or_judge_is_left(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("DEVKIT_ACCEPTANCE_SINCE", raising=False)
    pass_over(tmp_path, reap.idle_chrome.WINDOWLESS, stop=lambda _pid: "denied")
    assert measured(tmp_path, capsys) == [0, 1]
    pass_over(tmp_path, reap.idle_chrome.UNSEEN)
    assert measured(tmp_path, capsys) == [0, 1]


def test_no_logs_and_other_lines_count_nothing(tmp_path, capsys):
    assert measured(tmp_path, capsys) == [0, 0]
    assert check.ended(["junk chrome pid 1: no window open", "x"], dt.datetime.min) == 0
    assert check.left(["dev server pid 5 `vite`: x -- kept"]) == 0
