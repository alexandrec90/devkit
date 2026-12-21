"""`scripts/install-ssh-path.py`: `uv` runnable by an SSH login, which cannot follow the
link winget puts on PATH (8fa5ca07)."""

from __future__ import annotations

import sys

import pytest
from support import load_script

inst = load_script("scripts/install-ssh-path.py")

REAL = "C:\\Packages\\astral-sh.uv"
USER = "%USERPROFILE%\\bin;C:\\Links;C:\\npm"
FIXED = f"%USERPROFILE%\\bin;{REAL};C:\\Links;C:\\npm"


@pytest.fixture
def registry(monkeypatch):
    """A PC whose `uv` is a link in `C:\\Links`; a write lands in the dict."""
    held = {"user": USER, "links": {"C:\\Links\\uv.exe": f"{REAL}\\uv.exe"}}
    files = {f"{REAL}\\uv.exe", "C:\\Own\\uv.exe"}
    real = inst.machine_path.linked_folder

    def readlink(candidate):
        try:
            return held["links"][candidate]
        except KeyError:
            raise OSError("not a link") from None

    monkeypatch.setattr(
        inst.machine_path,
        "linked_folder",
        lambda tool, path, is_file=files.__contains__: real(tool, path, readlink, is_file),
    )
    monkeypatch.setattr(inst.machine_path, "user_path", lambda: held["user"])
    monkeypatch.setattr(inst, "write_user_path", lambda value: held.update(user=value))
    return held


def test_yes_puts_the_real_folder_ahead_of_the_link_and_the_check_goes_quiet(registry):
    assert inst.main(["--check"]) == 1
    assert inst.main(["--yes"]) == 0
    assert registry["user"] == FIXED, "no other entry moves or is expanded"
    assert inst.main(["--check"]) == 0
    assert inst.main(["--yes"]) == 0
    assert registry["user"] == FIXED


def test_a_folder_behind_the_link_is_moved_ahead_of_it(registry):
    """PowerShell over SSH takes the first uv.exe and fails on it, so last is not enough."""
    registry["user"] = f"{USER};{REAL}\\"
    assert inst.main(["--check"]) == 1
    assert inst.main(["--yes"]) == 0
    assert registry["user"] == FIXED


def test_a_dry_run_writes_nothing(registry, capsys):
    assert inst.main([]) == 0
    assert REAL in capsys.readouterr().out
    assert registry["user"] == USER


def test_uninstall_plans_then_removes_only_that_folder(registry):
    inst.main(["--yes"])
    assert inst.main(["--uninstall"]) == 0
    assert registry["user"] == FIXED, "the bare verb is a plan"
    assert inst.main(["--uninstall", "--yes"]) == 0
    assert registry["user"] == USER
    assert inst.main(["--uninstall", "--yes"]) == 0


@pytest.mark.parametrize(
    "state",
    [{"user": None}, {"links": {}}, {"user": f"C:\\Own;{USER}"}],
    ids=["no registry", "no link", "an install of its own ahead of the link"],
)
def test_nothing_to_do_is_left_alone(registry, state):
    registry.update(state)
    for argv in (["--check"], ["--yes"], ["--uninstall", "--yes"]):
        assert inst.main(argv) == 2


def test_a_registry_that_refuses_the_write_is_said(registry, monkeypatch, capsys):
    def refuse(_value):
        raise OSError("access denied")

    monkeypatch.setattr(inst, "write_user_path", refuse)
    assert inst.main(["--yes"]) == 2
    assert "REFUSED -- access denied" in capsys.readouterr().err


def test_nothing_is_applied_unless_yes_is_spelled():
    parse = inst.build_parser().parse_args
    assert [parse(argv).dry_run for argv in ([], ["--uninstall"], ["--yes"])] == [True, True, False]


def test_the_pure_halves(registry):
    assert inst.real_folder(USER) == inst.real_folder(FIXED) == REAL
    assert inst.with_folder("C:\\Links", REAL) == f"{REAL};C:\\Links"
    assert inst.without_folder(f"C:\\a;{REAL.upper()}\\;%X%", REAL) == "C:\\a;%X%"


def test_write_user_path_refuses_where_there_is_no_registry(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(OSError, match="only Windows"):
        inst.write_user_path("C:\\a")
