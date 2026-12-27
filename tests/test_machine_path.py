"""`scripts/machine_path.py`: a quote left open in the machine PATH, and what it hides."""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import machine_path

OPEN = 'C:\\Python314;C:\\Program Files\\WireGuard";C:\\Warp'
CLOSED = OPEN.replace('"', "")


def test_is_open_counts_what_closed_path_counts():
    assert machine_path.is_open(OPEN)
    for whole in (CLOSED, '"C:\\a;b";C:\\c', "", None):
        assert not machine_path.is_open(whole)


def test_hides_only_a_tool_the_pc_has_behind_an_open_quote(monkeypatch):
    monkeypatch.setattr(machine_path.shutil, "which", lambda tool: tool if tool == "uv" else None)
    assert machine_path.hides("uv", lambda: OPEN)
    assert not machine_path.hides("uv", lambda: CLOSED)
    assert not machine_path.hides("gone", lambda: OPEN)
    assert not machine_path.hides("", lambda: OPEN)


def test_the_registry_is_read_where_there_is_one():
    found = machine_path.machine_path()
    assert bool(found) == (sys.platform == "win32")


def test_the_users_registry_path_is_none_off_windows():
    if sys.platform != "win32":
        assert machine_path.user_path() is None
    else:
        assert machine_path.user_path() is None or isinstance(machine_path.user_path(), str)


def test_with_registry_appends_what_the_process_lacks_in_order():
    # 291ad399: a job's PATH missing node's and Docker's machine entries.
    readers = (
        lambda: 'C:\\Windows;"C:\\Program Files\\nodejs\\";C:\\Docker\\bin',
        lambda: "%HOME%\\bin;;c:\\windows\\",
    )
    merged = machine_path.with_registry(
        "C:\\Windows;C:\\uv", readers, lambda raw: raw.replace("%HOME%", "C:\\Users\\a")
    )
    assert merged.split(";") == [
        "C:\\Windows",
        "C:\\uv",
        "C:\\Program Files\\nodejs\\",
        "C:\\Docker\\bin",
        "C:\\Users\\a\\bin",
    ]


def _links(**targets):
    def readlink(candidate):
        try:
            return targets[candidate.split("\\")[1]]
        except KeyError:
            raise OSError(4390, "not a reparse point") from None

    return readlink


def test_linked_folder_is_where_the_first_tool_on_path_points():
    # 8fa5ca07: winget's link, which an SSH login can read and not follow.
    links = _links(Links="\\\\?\\C:\\Packages\\astral\\uv.exe", Near="..\\real\\uv.exe")
    none = set().__contains__
    find = machine_path.linked_folder
    assert find("uv", 'C:\\Windows;;"C:\\Links"', links, none) == "C:\\Packages\\astral"
    assert find("uv", "C:\\Near", links, none) == "C:\\real"
    assert find("uv", "C:\\Windows", links, none) == ""
    assert find("uv", "", links, none) == ""
    own = {"C:\\Own\\uv.exe"}.__contains__
    assert find("uv", "C:\\Own;C:\\Links", links, own) == "", "a real one before the link wins"


def test_linked_folder_follows_an_entry_that_is_itself_the_link():
    # #1240: nvm's `.nodejs`, a junction to the folder of its shims. Another tool's linked
    # folder on the way there says nothing about this one.
    def readlink(at):
        return {"C:\\Other": "C:\\Elsewhere", "C:\\nvm\\.nodejs": "\\\\?\\C:\\nvm\\.shim"}[at]

    def links(at):
        try:
            return readlink(at)
        except KeyError:
            raise OSError("not a link") from None

    # A window sees node.exe through the link as well; an SSH login does not.
    ssh = {"C:\\nvm\\.shim\\node.exe"}
    for files in (ssh, ssh | {"C:\\nvm\\.nodejs\\node.exe"}):
        found = machine_path.linked_folder(
            "node", "C:\\Other;C:\\nvm\\.nodejs", links, files.__contains__
        )
        assert found == "C:\\nvm\\.shim"


def test_holds_reads_an_entry_however_it_is_spelled(monkeypatch):
    monkeypatch.setenv("DEVKIT_TEST_HOME", "C:\\Users\\a")
    path = 'C:\\Windows;"$DEVKIT_TEST_HOME\\Bin\\"'
    assert machine_path.holds(path, "c:\\users\\A\\bin")
    assert not machine_path.holds(path, "C:\\Users\\a")
    assert not machine_path.holds("", "C:\\a")


def test_refresh_puts_a_folder_added_since_the_start_on_this_process_path(monkeypatch):
    monkeypatch.setenv("PATH", "C:\\old")
    monkeypatch.setattr(machine_path, "machine_path", lambda: "C:\\Windows")
    monkeypatch.setattr(machine_path, "user_path", lambda: "C:\\WinGet\\uv")
    machine_path.refresh(windows=False)
    assert os.environ["PATH"] == "C:\\old"
    for _again in range(2):  # a second read adds nothing
        machine_path.refresh(windows=True)
        assert os.environ["PATH"] == "C:\\old;C:\\Windows;C:\\WinGet\\uv"


def test_with_registry_keeps_the_path_when_nothing_can_be_read():
    assert machine_path.with_registry("C:\\a;C:\\b", (lambda: None,)) == "C:\\a;C:\\b"
