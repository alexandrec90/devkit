"""`scripts/setup-fixer-token.py`: one token per PC, made with one browser approval each."""

from __future__ import annotations

import subprocess
import sys
from typing import Any

import pytest
from support import load_script

setup = load_script("scripts/setup-fixer-token.py")

GOOD = "sk-ant-oat01-" + "a1_B-" * 18


@pytest.fixture(autouse=True)
def _pc_a(monkeypatch):
    monkeypatch.setattr(setup.rc_machine, "claude_executable", lambda *_a: "claude")
    monkeypatch.setattr(setup.handoff, "this_host", lambda: "pc-a")


def answers(code: int = 0, out: str = "", err: str = ""):
    seen = []

    def run(argv, **kw):
        seen.append((argv, kw))
        return subprocess.CompletedProcess(argv, code, out, err)

    answer: Any = run
    answer.seen = seen
    return answer


def test_each_pc_gets_a_token_of_its_own_over_stdin(monkeypatch, capsys):
    monkeypatch.setattr(setup.fleet, "known_here", lambda _root: None)
    monkeypatch.setattr(setup.fleet, "remote_for", lambda host, *a, **_k: ["ssh", host, *a[1:]])
    copied = iter([GOOD + "1\n", GOOD + "2\n"])
    run = answers()
    assert setup.main(["--pc", "pc-a", "--pc", "PC-B"], lambda: next(copied), run) == 0
    made = [argv for argv, _kw in run.seen]
    assert made[0] == made[2] == ["claude", "setup-token"]
    assert made[3] == ["ssh", "pc-b", "fixer_token.py", "store"]
    assert [kw.get("input") for _a, kw in run.seen] == [None, GOOD + "1", None, GOOD + "2"]
    assert GOOD not in capsys.readouterr().out + str(made)


def test_this_pc_stores_its_own_without_ssh():
    argv = setup.store_argv("pc-a", "pc-a", None)
    assert argv[0] == sys.executable and argv[-1] == "store"
    assert setup.store_argv("pc-b", "pc-a", None)[0] == "ssh"


@pytest.mark.parametrize(
    ("copied", "run", "why"),
    [
        (GOOD, answers(1), "did not finish"),
        ("something else", answers(), "not the token"),
    ],
)
def test_a_token_not_made_is_said_and_fails(capsys, copied, run, why):
    assert setup.main([], lambda: copied, run) == 1
    assert "NOT saved" in (said := capsys.readouterr().out) and why in said


def test_a_pc_that_refuses_the_token_says_why():
    def run(argv, **_kw):
        making = argv[-1] == "setup-token"
        return subprocess.CompletedProcess(argv, 0 if making else 1, "", "error: 401")

    assert setup.set_up("pc-a", "pc-a", None, lambda: GOOD, run) == "error: 401"


def test_the_token_is_read_off_the_clipboard_and_cleared_from_it(monkeypatch):
    monkeypatch.setattr(setup.shutil, "which", lambda _name: "powershell")
    monkeypatch.setattr("builtins.input", lambda _said: "")
    run = answers(0, GOOD)
    assert setup.clipboard(run) == GOOD
    [(argv, _kw)] = run.seen
    assert argv[-1].index("Get-Clipboard") < argv[-1].index("Set-Clipboard")


@pytest.mark.parametrize("shell", [None, "powershell"])
def test_with_no_clipboard_to_read_it_is_pasted_unseen(monkeypatch, shell):
    monkeypatch.setattr(setup.shutil, "which", lambda _name: shell)
    monkeypatch.setattr("builtins.input", lambda _said: "")
    monkeypatch.setattr(setup.getpass, "getpass", lambda _said: GOOD)
    assert setup.clipboard(answers(1)) == GOOD
