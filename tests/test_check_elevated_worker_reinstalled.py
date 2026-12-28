"""`checks/elevated_worker_reinstalled.py`: whether a PC's installed worker holds a change."""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))
import elevated_worker_reinstalled as check
from apps_stay_current import Off, Unreadable

HOST = "desktop-b9fc8vp"
OLD, FIX, LATER = b"old\n", b"fix\nline\n", b"later\n"


def sha(text: bytes) -> str:
    return hashlib.sha256(text).hexdigest().upper()


def answer(copy: str, task: str = "Ready") -> str:
    return f"== worker\r\n{copy}\r\n== task\r\n{task}\r\n== end\r\n"


@pytest.fixture
def history(monkeypatch: pytest.MonkeyPatch) -> None:
    """Three versions of the worker, `fix` the second."""
    made = {"old": OLD, "fix": FIX, "later": LATER}

    def git(*args: str) -> bytes:
        if args[0] == "show":
            return made[args[1].split(":")[0]]
        return b"later\nfix\n" if args[2] == "fix^..HEAD" else b"later\nfix\nold\n"

    monkeypatch.setattr(check, "git", git)


@pytest.mark.usefixtures("history")
@pytest.mark.parametrize(
    ("said", "numbers"),
    [
        pytest.param(answer(sha(OLD)), [0, 1, 0], id="not reinstalled yet"),
        pytest.param(answer(sha(FIX)), [1, 1, 0], id="reinstalled"),
        pytest.param(answer(sha(b"fix\r\nline\r\n")), [1, 1, 0], id="checked out with CRLF"),
        pytest.param(answer(sha(LATER), "Running"), [1, 1, 0], id="a later version, running"),
        pytest.param(answer(sha(b"else")), [0, 1, 1], id="no version of devkit's"),
        pytest.param(answer("missing"), [0, 0, 0], id="no copy"),
        pytest.param(answer(sha(FIX), "missing"), [1, 0, 0], id="no task"),
        pytest.param(answer(sha(FIX), "Disabled"), [1, 0, 0], id="task switched off"),
    ],
)
def test_the_numbers(
    said: str,
    numbers: list[int],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(check, "ask", lambda host, script: said)
    assert check.main([HOST, "fix"]) == 0
    names = ("worker_has_change", "worker_can_run", "worker_unknown")
    want = [f"{name} = {value}" for name, value in zip(names, numbers, strict=True)]
    assert capsys.readouterr().out.splitlines() == want


@pytest.mark.usefixtures("history")
@pytest.mark.parametrize(
    ("said", "code"),
    [
        pytest.param(Off("Connection timed out"), 255, id="off"),
        pytest.param(Unreadable("Permission denied"), 1, id="refused"),
        pytest.param("== worker\n", 1, id="cut short"),
        pytest.param(answer(""), 1, id="a copy that would not be read"),
    ],
)
def test_no_reading_is_no_number(
    said: str | Exception,
    code: int,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def ask(host: str, script: str) -> str:
        if isinstance(said, Exception):
            raise said
        return said

    monkeypatch.setattr(check, "ask", ask)
    assert check.main([HOST, "fix"]) == code
    out = capsys.readouterr()
    assert out.out == ""
    assert out.err


def test_a_commit_git_does_not_know_is_no_number(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(check, "ask", lambda host, script: answer(sha(FIX)))
    assert check.main([HOST, "0" * 40]) == 1
    assert capsys.readouterr().out == ""
