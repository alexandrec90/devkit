"""`scripts/under-load.py`: a busy PC simulated behind everything else running on it."""

from __future__ import annotations

import subprocess
import sys

import pytest
from support import REPO_ROOT, load_script

under_load = load_script("scripts/under-load.py")

SCRIPT = REPO_ROOT / "scripts" / "under-load.py"
PRIORITY = (
    "import ctypes; k = ctypes.windll.kernel32; "
    "k.GetCurrentProcess.restype = ctypes.c_void_p; "
    "k.GetPriorityClass.argtypes = (ctypes.c_void_p,); "
    "print(k.GetPriorityClass(k.GetCurrentProcess()))"
    if sys.platform == "win32"
    else "import os; print(os.nice(0))"
)


def _run(*args):
    """No timeout: what runs here yields to everything else on the PC by design, so beside
    a whole suite on every core it has no bound. 60 s was once not enough."""
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--workers", "1", *args],
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture
def burners(monkeypatch):
    """The real burners each test starts, so it can ask whether they are gone."""
    started = []
    start = under_load.start_burners

    def keep(count):
        found = start(count)
        started.extend(found)
        return found

    monkeypatch.setattr(under_load, "start_burners", keep)
    return started


def test_the_command_runs_at_the_lowest_priority_and_keeps_its_exit_code():
    """ebcc124f: a burner at a session's own normal priority starved every scheduled job."""
    done = _run("--", sys.executable, "-c", f"{PRIORITY}; raise SystemExit(7)")
    lowest = under_load.low_priority
    wanted = lowest.IDLE_PRIORITY_CLASS if sys.platform == "win32" else lowest.LOWEST_NICE
    assert (done.returncode, done.stdout.strip()) == (7, str(wanted)), done.stderr


def test_the_burners_are_gone_when_the_command_ends(burners):
    code = under_load.run([sys.executable, "-c", ""], 2, lower=lambda: True)
    assert code == 0
    assert len(burners) == 2
    assert all(burner.poll() is not None for burner in burners)


def test_stop_burners_ends_them_and_a_closed_pipe_does_too():
    """The pipe closing is what a killed parent leaves behind."""
    stopped, orphan = under_load.start_burners(2)
    under_load.stop_burners([stopped])
    assert stopped.poll() is not None
    assert orphan.poll() is None
    orphan.stdin.close()
    assert orphan.wait(timeout=30) == 0


def test_a_command_over_before_the_load_begins_starts_no_burner(burners):
    with under_load.load(1, after=60):
        pass
    assert burners == []


def test_nothing_runs_where_the_priority_cannot_be_lowered(burners, capsys):
    code = under_load.run([sys.executable, "-c", ""], 1, lower=lambda: False)
    assert code == under_load.EXIT_REFUSED
    assert burners == []
    assert "nothing was run" in capsys.readouterr().err


def test_a_command_that_is_not_there_is_said(burners, capsys):
    assert under_load.main(["--", "no-such-command-here"]) == under_load.EXIT_NOT_FOUND
    assert burners == []
    assert "not on PATH" in capsys.readouterr().err


def test_the_commands_own_options_are_left_to_it():
    args = under_load.build_parser().parse_args(["--after", "4", "--", "tool", "--workers", "x"])
    assert (args.after, args.command) == (4, ["tool", "--workers", "x"])
