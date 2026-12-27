"""`scripts/install-ssh-user-path.py`: the user PATH in an SSH login, which OpenSSH 10.4 drops
while the machine PATH holds a `%VAR%` (PowerShell/Win32-OpenSSH#2474)."""

from __future__ import annotations

import subprocess
import sys
import types

import pytest
from support import load_script

inst = load_script("scripts/install-ssh-user-path.py")

RAW = "C:\\Git;%SystemRoot%\\system32;%SYSTEMROOT%;C:\\WSL\\"
PLAIN = "C:\\Git;C:\\WINDOWS\\system32;C:\\WINDOWS;C:\\WSL\\"
BROKEN = "OpenSSH_for_Windows_10.4p1 Win32-OpenSSH-GitHub, LibreSSL 4.3.3"


@pytest.fixture
def pc(monkeypatch):
    """A PC running the affected server; a write lands in the dict."""
    held = {"path": RAW, "sshd": BROKEN, "elevated": True, "peers": ["alex-pc"]}
    monkeypatch.setenv("SystemRoot", "C:\\WINDOWS")
    monkeypatch.setattr(inst.machine_path, "machine_path", lambda: held["path"])
    monkeypatch.setattr(inst, "sshd_version", lambda: held["sshd"])
    monkeypatch.setattr(inst, "is_elevated", lambda: held["elevated"])
    monkeypatch.setattr(inst, "peers", lambda: held["peers"])
    monkeypatch.setattr(inst, "write_machine_path", lambda value: held.update(path=value))
    return held


def test_yes_writes_the_variables_out_and_the_check_goes_quiet(pc):
    assert inst.main(["--check"]) == 1
    assert inst.main(["--yes"]) == 0
    assert pc["path"] == PLAIN, "every folder, in its place"
    assert inst.main(["--check"]) == 0
    assert inst.main(["--yes"]) == 0
    assert pc["path"] == PLAIN


def test_a_dry_run_and_an_uninstall_write_nothing(pc, capsys):
    assert inst.main([]) == 0
    assert PLAIN in capsys.readouterr().out
    assert inst.main(["--uninstall", "--yes"]) == 0
    assert pc["path"] == RAW


@pytest.mark.parametrize(
    "state",
    [
        {"sshd": ""},
        {"sshd": "OpenSSH_for_Windows_9.5p2, LibreSSL 3.8.2"},
        {"sshd": "OpenSSH_for_Windows_10.40p1"},
        {"path": None},
        {"path": f"{RAW};%USERPROFILE%\\bin"},
        {"elevated": False, "peers": []},
    ],
)
def test_what_is_not_this_fault_or_not_safe_is_left_alone(pc, state, capsys):
    pc.update(state)
    before = pc["path"]
    assert inst.main(["--check"]) == 2
    assert inst.main(["--yes"]) == 2
    assert pc["path"] == before
    assert capsys.readouterr().out.count("left alone") == 2


def test_unelevated_it_goes_through_a_peer_and_a_peers_run_does_not(pc, monkeypatch, capsys):
    sent = []
    pc["elevated"] = False
    monkeypatch.setattr(
        inst.ssh_hop,
        "through_a_peer",
        lambda command, hosts: sent.append((command, hosts)) or (0, "through alex-pc: ok"),
    )
    assert inst.main(["--yes"]) == 0
    assert pc["path"] == RAW and "through alex-pc: ok" in capsys.readouterr().out
    [(command, hosts)] = sent
    assert command[-2:] == ["--yes", "--here"] and hosts == ["alex-pc"]
    assert command[1].endswith("scripts/install-ssh-user-path.py")
    assert inst.main(["--yes", "--here"]) == 0
    assert pc["path"] == PLAIN and len(sent) == 1


def test_a_refused_write_and_one_that_does_not_stick_are_failures(pc, monkeypatch, capsys):
    monkeypatch.setattr(inst, "write_machine_path", lambda _value: None)
    assert inst.main(["--yes"]) == 2
    assert "does not read back" in capsys.readouterr().err

    def denied(_value):
        raise OSError("access denied")

    monkeypatch.setattr(inst, "write_machine_path", denied)
    assert inst.apply(PLAIN) == (2, "FAILED: access denied")


def test_settle_plans_where_it_would_write(pc, capsys):
    pc["elevated"] = False
    assert inst.settle(PLAIN, inst.build_parser().parse_args([])) == 0
    assert "through a peer" in capsys.readouterr().out


def test_written_out_replaces_only_what_every_account_shares():
    env = {"SYSTEMROOT": "C:\\W", "ProgramFiles(x86)": "C:\\P86", "USERPROFILE": "C:\\me"}
    path = "%systemroot%;%ProgramFiles(x86)%\\x;%USERPROFILE%\\y;%windir%"
    assert inst.written_out(path, env) == "C:\\W;C:\\P86\\x;%USERPROFILE%\\y;%windir%"


def test_write_machine_path_refuses_where_there_is_no_registry(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(OSError, match="only Windows"):
        inst.write_machine_path(PLAIN)
    assert inst.sshd_version() == ""


def test_sshd_version_is_what_the_service_s_program_says(monkeypatch):
    asked = []

    class Key:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return None

    def run(argv, **_kwargs):
        asked.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", f"{BROKEN}\n")

    winreg = types.SimpleNamespace(
        HKEY_LOCAL_MACHINE=0,
        OpenKey=lambda *_a: Key(),
        QueryValueEx=lambda *_a: ('"C:\\Open SSH\\sshd.exe"', 2),
    )
    monkeypatch.setitem(sys.modules, "winreg", winreg)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(inst.subprocess, "run", run)
    assert inst.sshd_version() == BROKEN
    assert asked == [["C:\\Open SSH\\sshd.exe", "-V"]]

    def hangs(argv, **_kwargs):
        raise subprocess.TimeoutExpired(argv, 1)

    monkeypatch.setattr(inst.subprocess, "run", hangs)
    assert inst.sshd_version() == ""
