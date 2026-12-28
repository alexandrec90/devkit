"""`checks/old_node_retired.py`: whether a PC still has a Node that is out of support."""

from __future__ import annotations

import datetime as _dt
import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import old_node_retired as check

HOST = "desktop-b9fc8vp"
TODAY = _dt.date(2026, 12, 28)
FEED = [{"cycle": "26", "eol": "2029-04-30"}, {"cycle": "20", "eol": "2026-04-30"}]
BOTH = "* 26.15.1  (default)\n  20.20.2  \n"
NEW = "* 26.15.1  (default)\n"


def hold(until: _dt.date) -> check.pc_packages.Hold:
    return check.pc_packages.Hold(HOST, "nvm.NodeJS.20", TODAY, until)


def test_only_a_good_hold_excuses_an_old_node():
    assert check.left(HOST, BOTH, {"20"}, [], TODAY) == ["nvm.NodeJS.20"]
    assert check.left(HOST, NEW, {"20"}, [], TODAY) == []
    good, past = hold(TODAY + _dt.timedelta(days=90)), hold(TODAY)
    assert check.left(HOST, BOTH, {"20"}, [good], TODAY) == []
    assert check.left(HOST, BOTH, {"20"}, [past], TODAY) == ["nvm.NodeJS.20"]


def answer(monkeypatch, listing: str, node: str, code: int = 0, stderr: str = "") -> None:
    def run(argv, **_kwargs):
        said = listing if "nvm" in argv else node
        return subprocess.CompletedProcess(argv, code, said, stderr)

    monkeypatch.setattr(check.subprocess, "run", run)
    monkeypatch.setattr(check.update_coverage, "fetch", lambda _url: json.dumps(FEED).encode())
    monkeypatch.setattr(check.pc_packages, "load_holds", list)


@pytest.mark.parametrize(
    ("listing", "node", "retired", "supported"),
    [(BOTH, "v26.15.1\n", 0, 1), (NEW, "v26.15.1\n", 1, 1), (NEW, "v20.20.2\n", 1, 0)],
)
def test_both_readings(monkeypatch, capsys, listing, node, retired, supported):
    answer(monkeypatch, listing, node)
    assert check.main([HOST]) == 0
    said = [line for line in capsys.readouterr().out.splitlines() if " = " in line]
    assert said == [f"old_node_retired = {retired}", f"default_node_supported = {supported}"]


def test_a_pc_that_is_off_is_no_reading(monkeypatch, capsys):
    words = "ssh: connect to host desktop-b9fc8vp port 22: Connection timed out"
    answer(monkeypatch, "", "", 255, words)
    with pytest.raises(SystemExit) as ended:
        check.main([HOST])
    assert ended.value.code == 255
    said = capsys.readouterr()
    assert words in said.err
    assert " = " not in said.out


def test_an_answer_with_no_node_is_no_reading(monkeypatch, capsys):
    answer(monkeypatch, "No installations recognized.\n", "v26.15.1\n")
    assert check.main([HOST]) == 1
    assert " = " not in capsys.readouterr().out
