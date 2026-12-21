"""checks/stand_downs_named.py: the measure robo QA wrote when devkit #1200 failed."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from types import SimpleNamespace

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


def test_a_job_with_its_setting_unset_is_counted_apart(tmp_path, monkeypatch, capsys):
    """The report leaves `devkit-rc-servers` out while nothing is served (1842f46c); the
    measure counts it apart, and still calls any other unnamed job silent."""
    monkeypatch.syspath_prepend(str(CHECK.parents[1] / "scripts"))
    import harness_state
    import schedule_health

    names = ["devkit-rc-servers", "devkit-release"]
    ledger = tmp_path / "ledger.json"
    ledger.write_text(json.dumps({"jobs": names}), encoding="utf-8")
    (tmp_path / "projects.toml").write_text("projects = []\n", encoding="utf-8")
    jobs = [SimpleNamespace(name=name, enabled=False) for name in names]
    monkeypatch.setattr(harness_state, "LEDGER", ledger)
    monkeypatch.setattr(schedule_health, "query", lambda *a, **k: jobs)
    monkeypatch.setattr(schedule_health, "report", lambda *a, **k: [])
    assert span.main(tmp_path) == 0
    read = ac.readings(capsys.readouterr().out)
    assert read["stood_down_disabled"] == 2
    assert read["stood_down_unconfigured"] == 1
    assert read["silent_overdue"] == 1


def test_the_check_is_red_on_any_silent_job():
    check = ac.parse(CHECK.stem, CHECK.read_text(encoding="utf-8"))
    assert ac.judge(check, ac.readings("stood_down_disabled = 3\nsilent_overdue = 0\n")).passed
    red = ac.judge(check, ac.readings("stood_down_disabled = 3\nsilent_overdue = 3\n"))
    assert not red.passed
