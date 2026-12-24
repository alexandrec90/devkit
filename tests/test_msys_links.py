"""`msys_links.py`: Git Bash's own process tree, read where Windows' parent links are dead."""

from __future__ import annotations

import shutil
import subprocess
import sys
import time

import pytest
from support import load_script

msys_links = load_script("scripts/msys_links.py")

# Read off this desk on 2026-12-24 while `timeout 60 python ...` ran under a session.
PS = """\
      PID    PPID    PGID     WINPID   TTY         UID    STIME COMMAND
     3644    3634    3634      14648  ?         197615 11:49:31 /usr/bin/ps
     3634       1    3634      21100  ?         197615   Dec 23 /usr/bin/bash
S    3638    3636    3636      17532  pty0      197615 11:49:28 /c/Python314/python
     3636    3634    3636       8584  ?         197615 11:49:28 /usr/bin/timeout
"""


def answering(stdout="", code=0):
    return lambda argv: subprocess.CompletedProcess(argv, code, stdout, "")


@pytest.fixture
def git(tmp_path):
    """A Git for Windows root holding a `ps.exe`, and the `git` a PATH lookup returns."""
    ps = tmp_path / "Git" / "usr" / "bin" / "ps.exe"
    ps.parent.mkdir(parents=True)
    ps.touch()
    return str(tmp_path / "Git" / "cmd" / "git.exe")


def test_every_windows_pid_gets_its_chain_nearest_first():
    assert msys_links.parse(PS) == {
        14648: (21100,),
        21100: (),
        17532: (8584, 21100),
        8584: (21100,),
    }


def test_a_loop_of_recycled_pids_ends():
    looped = " 5 6 5 50 ? 1 x a\n 6 5 5 60 ? 1 x b\n"
    assert msys_links.parse(looped) == {50: (60,), 60: (50,)}


def test_ps_is_found_from_any_git_in_the_install(git, tmp_path):
    ps = tmp_path / "Git" / "usr" / "bin" / "ps.exe"
    assert msys_links.find_ps(git) == ps
    assert msys_links.find_ps(str(tmp_path / "Git" / "ucrt64" / "bin" / "git.exe")) == ps
    assert msys_links.find_ps(None) is None
    assert msys_links.find_ps(str(tmp_path / "elsewhere" / "git.exe")) is None


def test_read_asks_that_ps(git):
    asked = []

    def run(argv):
        asked.append(argv)
        return subprocess.CompletedProcess(argv, 0, PS, "")

    links, why = msys_links.read(run, git, windows=True)
    assert links == msys_links.parse(PS) and why == ""
    assert asked[0][0].endswith("ps.exe") and asked[0][1:] == ["-el"]


def test_a_machine_without_git_bash_has_no_links_to_lose(tmp_path):
    def never(argv):
        raise AssertionError(argv)

    assert msys_links.read(never, str(tmp_path / "git.exe"), windows=True) == ({}, "")
    assert msys_links.read(never, windows=False) == ({}, "")


def test_a_ps_that_fails_is_unknown_and_says_why(git):
    def raising(error):
        def run(argv):
            raise error

        return run

    for run, said in (
        (answering(PS, code=3), "exited 3"),
        (answering("      PID    PPID\n"), "listed no process"),
        (raising(subprocess.TimeoutExpired("ps", 60)), "did not answer"),
        (raising(OSError("gone")), "could not run: gone"),
    ):
        links, why = msys_links.read(run, git, windows=True)
        assert links is None and said in why


def test_ps_output_that_is_not_utf_8_is_still_read():
    """`ps` prints paths in bytes no code page promises, and one must not lose the list."""
    code = "import sys; sys.stdout.buffer.write(b'7 1 7 70 ? 1 x /c/\\x81\\n')"
    result = msys_links.run_ps([sys.executable, "-c", code])
    assert result.returncode == 0
    assert msys_links.parse(result.stdout) == {70: ()}


@pytest.mark.local
def test_a_command_git_bash_execs_is_linked_to_the_shell_above_it():
    """The defect itself, against the real `ps`: 451d7a56's `timeout` under a live bash."""
    ps = msys_links.find_ps(shutil.which("git"))
    if ps is None:
        pytest.fail("this test needs Git for Windows, and no `ps.exe` was found beside `git`")
    shell = subprocess.Popen(
        [str(ps.with_name("bash.exe")), "-c", "/usr/bin/timeout 30 /usr/bin/cat; true"],
        stdin=subprocess.PIPE,
        creationflags=msys_links.rc_machine.NO_WINDOW,
    )
    try:
        deadline = time.monotonic() + 20
        below = []
        while not below and time.monotonic() < deadline:
            links, why = msys_links.read()
            assert links is not None, why
            below = [pid for pid, above in links.items() if shell.pid in above]
            time.sleep(0.2)
        assert below
    finally:
        shell.communicate(timeout=30)
