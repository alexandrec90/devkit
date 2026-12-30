"""checks/outcome_watched.py: the measure of whether a signed-out PC is told to the owner."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest
from support import load_script

probe = load_script("checks/outcome_watched.py")
watch = load_script("scripts/outcome_watch.py")
NOW = dt.datetime(2026, 12, 30, 12, 0, tzinfo=dt.UTC)


def ago(**delta) -> str:
    return (NOW - dt.timedelta(**delta)).isoformat()


LONG_AGO = ago(hours=5)


def deployed(tmp_path: Path, *, signed_out="signed out", seen=LONG_AGO, told="", age=10) -> Path:
    where = tmp_path / watch.REPORT.parent
    where.mkdir(parents=True)
    report = {"when": ago(minutes=age), "signed_out": signed_out}
    (tmp_path / watch.REPORT).write_text(json.dumps(report), encoding="utf-8")
    first = {watch.CANNOT_SEND: seen} if seen else {}
    (tmp_path / watch.STATE).write_text(json.dumps({"first": first}), encoding="utf-8")
    if told:
        at = dt.datetime.fromisoformat(told)
        watch.notices.record(
            "outcome", REAL_TITLE, "pc-b: signed out.", attention=True, root=tmp_path, now=at
        )
    return tmp_path


def signed_out_problem() -> str:
    report = {"host": "pc-b", "when": NOW.isoformat(), "dispatches": True, "signed_out": "out"}
    peer = {"host": "pc-a", "when": NOW.isoformat(), "dispatches": False}
    problems = watch.judge(watch.Fleet((report, peer)), NOW)
    return next(p.title for p in problems if p.kind == watch.CANNOT_SEND)


REAL_TITLE = signed_out_problem()


@pytest.mark.parametrize(
    ("given", "untold", "good"),
    [
        ({"told": ago(hours=4)}, 0, True),
        ({}, 1, False),
        ({"told": ago(hours=40)}, 1, False),
        ({"seen": ago(minutes=20)}, 0, True),
        ({"seen": ""}, 1, False),
        ({"told": ago(hours=4), "age": 200}, 0, False),
    ],
)
def test_signed_out_is_good_only_when_told_within_the_hour(tmp_path, given, untold, good):
    found = probe.measure(deployed(tmp_path, **given), True, NOW)
    assert found["signed_out_untold"] == untold and probe.settled(found) is good


def test_a_report_that_says_signed_in_when_it_is_not_is_a_miss(tmp_path):
    root = deployed(tmp_path, signed_out="", told=ago(hours=4))
    assert probe.measure(root, True, NOW)["report_wrong_about_login"] == 1
    assert probe.settled(probe.measure(root, False, NOW))


def test_a_pc_never_looked_at_and_a_login_nobody_can_read_are_misses(tmp_path):
    found = probe.measure(tmp_path, False, NOW)
    assert found["report_age_minutes"] == probe.NO_REPORT and not probe.settled(found)
    (tmp_path / "b").mkdir()
    found = probe.measure(deployed(tmp_path / "b"), None, NOW)
    assert "signed_out_untold" not in found and not probe.settled(found)


def test_sessions_are_the_automated_ones_claude_answered_today(tmp_path):
    def write(name: str, text: str, model: str, at: str) -> None:
        path = tmp_path / "p" / f"{name}.jsonl"
        path.parent.mkdir(exist_ok=True)
        lines = [
            {"type": "user", "timestamp": at, "message": {"content": [{"text": text}]}},
            {"type": "assistant", "message": {"model": model}},
        ]
        path.write_text("".join(json.dumps(x) + "\n" for x in lines), encoding="utf-8")

    for number, opening in enumerate(watch.OPENINGS):
        write(f"real{number}", f"{opening} Go.", "claude", ago(hours=1 + number))
    write("died", f"{watch.OPENINGS[0]} Go.", watch.NO_REPLY, ago(hours=3))
    write("old", f"{watch.OPENINGS[0]} Go.", "claude", ago(hours=30))
    write("person", "Fix my app", "claude", ago(hours=1))
    assert probe.sessions(tmp_path, NOW) == len(watch.OPENINGS)


def test_it_prints_what_the_check_bounds(tmp_path, monkeypatch, capsys):
    import tomllib

    monkeypatch.setattr(probe, "WAIT", 0)
    monkeypatch.setattr(probe, "signed_out", lambda: True)
    monkeypatch.setattr(probe, "sessions", lambda _root, _now: 2)
    assert probe.main([str(deployed(tmp_path))]) == 0
    printed = {line.split(" = ")[0] for line in capsys.readouterr().out.splitlines()}
    check = Path(probe.__file__).with_name("outcome-watched.toml").read_text(encoding="utf-8")
    assert printed == set(tomllib.loads(check)["measure"])


def test_a_login_is_read_from_the_cli(monkeypatch):
    def cli(out: str):
        monkeypatch.setattr(
            probe.subprocess, "run", lambda *_a, **_k: probe.subprocess.CompletedProcess([], 0, out)
        )
        monkeypatch.setattr(probe.shutil, "which", lambda _name: "claude")
        return probe.signed_out()

    assert cli('{"loggedIn": false}') is True
    assert cli('{"loggedIn": true}') is False
    assert cli("not json") is None
