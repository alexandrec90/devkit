"""`scripts/install-ssh-python.py`: uv's Pythons startable by an SSH login, which is refused
the junctions uv makes (robo QA of devkit #1203)."""

from __future__ import annotations

import os
import subprocess

import pytest
from support import load_script

inst = load_script("scripts/install-ssh-python.py")

LINK = "cpython-3.14-windows-x86_64-none"
REAL = "cpython-3.14.11-windows-x86_64-none"


@pytest.fixture
def pc(tmp_path, monkeypatch):
    """A PC with one uv junction, refused until this process makes it again."""
    root = tmp_path / "python"
    root.mkdir()
    held = {"refused": [root / LINK], "elevated": False, "peers": ["alex-pc"], "relinked": []}

    def relink(link):
        held["relinked"].append(link)
        held["refused"].remove(link)

    monkeypatch.setattr(inst, "WINDOWS", True)
    monkeypatch.setattr(inst, "python_root", lambda: root)
    monkeypatch.setattr(inst, "junctions", lambda _root: [root / LINK])
    monkeypatch.setattr(
        inst, "refused", lambda links: [link for link in links if link in held["refused"]]
    )
    monkeypatch.setattr(inst, "is_elevated", lambda: held["elevated"])
    monkeypatch.setattr(inst, "peers", lambda: held["peers"])
    monkeypatch.setattr(inst, "relink", relink)
    return held


def test_elevated_it_makes_the_junction_again_and_the_check_goes_quiet(pc):
    pc["elevated"] = True
    assert inst.main(["--check"]) == 1
    assert inst.main(["--yes"]) == 0
    assert len(pc["relinked"]) == 1
    assert inst.main(["--check"]) == 0
    assert inst.main(["--yes"]) == 0
    assert len(pc["relinked"]) == 1, "a junction already followed is never touched"


def test_the_printed_fix_names_an_interpreter_that_login_can_start(pc, capsys):
    assert inst.main(["--check"]) == 1
    said = capsys.readouterr().err
    assert f"Re-run: {inst.elevated_request.real_interpreter()} {inst.SCRIPT} --yes" in said


def test_unelevated_it_has_a_peer_do_it(pc, monkeypatch, capsys):
    monkeypatch.setattr(inst, "through_a_peer", lambda hosts: (0, f"through {hosts[0]}: ok"))
    assert inst.main(["--yes"]) == 0
    assert pc["relinked"] == [], "an unelevated junction would be refused again"
    assert "through alex-pc: ok" in capsys.readouterr().out


def test_a_peers_run_never_goes_on_to_another_peer(pc, monkeypatch):
    monkeypatch.setattr(inst, "through_a_peer", lambda _hosts: pytest.fail("an endless hop"))
    assert inst.main(["--yes", "--here"]) == 0
    assert len(pc["relinked"]) == 1


def test_a_dry_run_changes_nothing(pc, capsys):
    assert inst.main([]) == 0
    assert "through a peer" in capsys.readouterr().out
    assert pc["relinked"] == []


def test_a_junction_still_refused_afterwards_is_a_failure(pc, monkeypatch, capsys):
    monkeypatch.setattr(inst, "relink", lambda _link: None)
    assert inst.main(["--yes", "--here"]) == 2
    assert f"FAILED: still refused after being made again: {LINK}" in capsys.readouterr().err


def test_a_junction_that_cannot_be_made_is_a_failure(pc, monkeypatch, capsys):
    def denied(_link):
        raise OSError("access denied")

    monkeypatch.setattr(inst, "relink", denied)
    assert inst.main(["--yes", "--here"]) == 2
    assert "FAILED: access denied" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [["--check"], ["--yes"]])
def test_with_no_peer_no_python_or_no_windows_it_is_left_alone(pc, monkeypatch, argv, capsys):
    pc["peers"] = []
    assert inst.main(argv) == 2
    monkeypatch.setattr(inst, "python_root", lambda: None)
    assert inst.main(argv) == 2
    monkeypatch.setattr(inst, "WINDOWS", False)
    assert inst.main(argv) == 2
    assert capsys.readouterr().out.count("left alone") == 3


def test_uninstall_touches_nothing(pc):
    assert inst.main(["--uninstall", "--yes"]) == 0
    assert pc["relinked"] == []


def test_the_first_peer_that_answers_runs_it_back_here(monkeypatch):
    calls = []

    def run(argv, _timeout):
        calls.append(argv)
        return (255, "timed out") if argv.count("off") else (0, "noise\ninstall: done\n")

    monkeypatch.setattr(inst.handoff, "this_host", lambda: "desktop-here")
    monkeypatch.setattr(inst, "here_command", lambda: ["py.exe", "s.py", "--yes", "--here"])
    assert inst.through_a_peer(["off", "on", "spare"], run) == (0, "through on: install: done")
    assert len(calls) == 2
    ssh = list(inst.fleet.SSH)
    back = ["desktop-here", "py.exe", "s.py", "--yes", "--here"]
    assert calls[1] == [*ssh, "on", *ssh, *back]


def test_a_failure_there_is_a_failure_here_and_every_peer_off_is_not(monkeypatch):
    monkeypatch.setattr(inst, "here_command", lambda: ["py.exe"])
    code, said = inst.through_a_peer(["on"], lambda *_a: (2, "FAILED: denied"))
    assert (code, said) == (2, "through on: FAILED: denied")
    code, said = inst.through_a_peer(["a", "b"], lambda *_a: (255, ""))
    assert code == 0 and "none of a, b answered" in said


def test_a_path_with_a_space_is_refused_before_two_shells_split_it(monkeypatch):
    monkeypatch.setattr(inst, "here_command", lambda: ["C:\\a b\\python.exe"])
    code, said = inst.through_a_peer(["on"], lambda *_a: pytest.fail("sent"))
    assert code == 2 and "space" in said


def test_here_command_is_this_script_and_a_real_interpreter():
    python, script, *flags = inst.here_command()
    assert python != "python" and flags == ["--yes", "--here"]
    assert script.endswith("scripts/install-ssh-python.py")


def test_peers_are_the_ones_devkit_set_up(tmp_path, monkeypatch):
    monkeypatch.setattr(inst.Path, "home", lambda: tmp_path)
    assert inst.peers() == []
    (tmp_path / ".ssh").mkdir()
    (tmp_path / ".ssh" / "config").write_text("Host mine\n  User me\n", encoding="utf-8")
    assert inst.peers() == [], "a host the person wrote is not a way back here"


def test_python_root_is_uvs_own_folder(tmp_path, monkeypatch):
    monkeypatch.delenv("UV_PYTHON_INSTALL_DIR", raising=False)
    monkeypatch.setenv("APPDATA", str(tmp_path))
    assert inst.python_root() is None
    (tmp_path / "uv" / "python").mkdir(parents=True)
    assert inst.python_root() == tmp_path / "uv" / "python"
    monkeypatch.setenv("UV_PYTHON_INSTALL_DIR", str(tmp_path))
    assert inst.python_root() == tmp_path


def test_replace_all_and_settle_say_which_junctions(pc, capsys):
    links = [inst.python_root() / LINK]
    args = inst.build_parser().parse_args(["--here"])
    assert inst.settle(links, args) == 0
    assert f"Would make again, here: {inst.named(links)}" in capsys.readouterr().out
    assert inst.replace_all(links) == (0, f"an SSH login can now follow {LINK}")


def test_drop_never_removes_a_folder_that_is_not_a_junction(tmp_path):
    (tmp_path / REAL).mkdir()
    inst.drop(tmp_path / REAL)
    inst.drop(tmp_path / "gone")
    assert (tmp_path / REAL).is_dir()


# --- the real thing: Windows' junctions and its redirection-trust policy ---------


@pytest.fixture
def install(tmp_path):
    """A uv-shaped install and its junction, made by this process."""
    (tmp_path / REAL).mkdir()
    (tmp_path / REAL / "python.exe").write_bytes(b"")
    inst.make_junction(str(tmp_path / REAL), tmp_path / LINK)
    return tmp_path


@pytest.mark.local
def test_a_junction_made_again_leads_to_the_same_files(install):
    link = install / LINK
    before = os.readlink(link)
    inst.relink(link)
    assert os.readlink(link) == before
    assert (link / "python.exe").is_file()
    assert sorted(path.name for path in install.iterdir()) == sorted([LINK, REAL])


@pytest.mark.local
def test_a_run_killed_between_its_renames_is_finished_by_the_next(install):
    link = install / LINK
    link.rename(install / (LINK + inst.SPENT))
    assert inst.junctions(install) == [] and inst.cut_short(install) == [link]
    inst.relink(link)
    assert (link / "python.exe").is_file() and inst.cut_short(install) == []


@pytest.mark.local
def test_a_rename_that_fails_puts_the_old_junction_back(install, monkeypatch):
    link, rename = install / LINK, inst.Path.rename

    def fails(self, target):
        if self.name.endswith(inst.FRESH):
            raise OSError("in use")
        return rename(self, target)

    monkeypatch.setattr(inst.Path, "rename", fails)
    with pytest.raises(OSError, match="in use"):
        inst.relink(link)
    assert (link / "python.exe").is_file()
    assert inst.junctions(install) == [link]


@pytest.mark.local
def test_refused_is_what_the_policy_refuses(install):
    """An unelevated process's junction is refused; an administrator's is followed."""
    link = install / LINK
    assert inst.refused([link]) == ([] if inst.is_elevated() else [link])
    assert inst.refused([]) == []


@pytest.mark.local
def test_a_probe_that_cannot_run_is_an_error_not_a_pass(install, monkeypatch):
    failed = subprocess.CompletedProcess([], 1, "", "Traceback\nboom")
    monkeypatch.setattr(inst.subprocess, "run", lambda *_a, **_k: failed)
    with pytest.raises(OSError, match="boom"):
        inst.refused([install / LINK])
