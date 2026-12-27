"""`scripts/ssh_hop.py`: a script run back on this PC as an administrator, through a peer."""

from __future__ import annotations

import sys

import pytest
from support import REPO_ROOT, load_script

hop = load_script("scripts/ssh_hop.py")

BACK = ["py.exe", "s.py", "--yes", "--here"]


def test_the_first_peer_that_answers_runs_it_back_here(monkeypatch):
    calls = []

    def run(argv, _timeout):
        calls.append(argv)
        return (255, "timed out") if argv.count("off") else (0, "noise\ninstall: done\n")

    monkeypatch.setattr(hop.handoff, "this_host", lambda: "desktop-here")
    said = hop.through_a_peer(BACK, ["off", "on", "spare"], run)
    assert said == (0, "through on: install: done")
    assert len(calls) == 2
    ssh = list(hop.fleet.SSH)
    assert calls[1] == [*ssh, "on", *ssh, "desktop-here", *BACK]


def test_a_failure_there_is_a_failure_here_and_every_peer_off_is_not():
    code, said = hop.through_a_peer(BACK, ["on"], lambda *_a: (2, "FAILED: denied"))
    assert (code, said) == (2, "through on: FAILED: denied")
    code, said = hop.through_a_peer(BACK, ["a", "b"], lambda *_a: (255, ""))
    assert code == 0 and "none of a, b answered" in said


def test_a_path_with_a_space_is_refused_before_two_shells_split_it():
    code, said = hop.through_a_peer(
        ["C:\\a b\\python.exe"], ["on"], lambda *_a: pytest.fail("sent")
    )
    assert code == 2 and "space" in said


def test_here_command_is_that_script_and_a_real_interpreter():
    python, script, *flags = hop.here_command(REPO_ROOT / "scripts" / "install-ssh-python.py")
    assert python != "python" and flags == ["--yes", "--here"]
    assert script.endswith("scripts/install-ssh-python.py")


def test_peers_are_the_ones_devkit_set_up(tmp_path, monkeypatch):
    monkeypatch.setattr(hop.Path, "home", lambda: tmp_path)
    assert hop.peers() == []
    (tmp_path / ".ssh").mkdir()
    (tmp_path / ".ssh" / "config").write_text("Host mine\n  User me\n", encoding="utf-8")
    assert hop.peers() == [], "a host the person wrote is not a way back here"


def test_nothing_but_windows_is_elevated(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    assert hop.is_elevated() is False
