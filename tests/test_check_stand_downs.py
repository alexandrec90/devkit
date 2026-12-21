"""checks/stand_downs_named.py: the measure robo QA wrote when devkit #1200 failed."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import acceptance as ac
from support import load_script

span = load_script("checks/stand_downs_named.py")

CHECK = Path(__file__).resolve().parents[1] / ac.CHECKS_DIR / "stand-downs-named.toml"
NOW = dt.datetime(2026, 12, 21, 12, tzinfo=dt.UTC)
LIMIT = dt.timedelta(days=7)


def test_an_undated_job_no_line_names_is_silent():
    assert span.silent(["devkit-release"], {}, [], NOW, LIMIT) == ["devkit-release"]


def test_a_job_a_line_names_is_not_silent():
    lines = ["devkit-release: stood down past the limit -- since 2026-11-30"]
    assert span.silent(["devkit-release"], {}, lines, NOW, LIMIT) == []


def test_a_recent_dated_job_may_stay_quiet_and_an_old_one_may_not():
    since = {"devkit-a": "2026-12-20T00:00:00+00:00", "devkit-b": "2026-11-30T00:00:00"}
    assert span.silent(["devkit-a", "devkit-b"], since, [], NOW, LIMIT) == ["devkit-b"]


def test_an_unreadable_date_counts_as_undated():
    assert span.silent(["devkit-a"], {"devkit-a": "soon"}, [], NOW, LIMIT) == ["devkit-a"]


def test_the_check_is_red_on_any_silent_job():
    check = ac.parse(CHECK.stem, CHECK.read_text(encoding="utf-8"))
    assert ac.judge(check, ac.readings("stood_down_disabled = 3\nsilent_overdue = 0\n")).passed
    red = ac.judge(check, ac.readings("stood_down_disabled = 3\nsilent_overdue = 3\n"))
    assert not red.passed
