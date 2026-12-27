"""`scripts/detached.py`: a long command that ends when it is done, not when its session is."""

from __future__ import annotations

import datetime as _dt
import json
import os
import subprocess
import sys
from types import SimpleNamespace

import detached
import fix_reports
import pytest

PY = sys.executable


@pytest.fixture
def root(tmp_path):
    (tmp_path / "devkit").mkdir()
    return tmp_path / "devkit"


def _write(root, name, **state):
    where = detached.job_dir(name, root)
    where.mkdir(parents=True, exist_ok=True)
    (where / detached.STATE).write_text(json.dumps(state), encoding="utf-8")
    return where


def test_a_command_runs_to_its_end_and_the_wait_exits_with_its_code(root, tmp_path, capsys):
    """c42642d0: a session's own background task was killed 28 minutes into a database
    migration. Started here, the command belongs to no session."""
    script = "import os; print('in', os.getcwd()); raise SystemExit(7)"
    assert detached.start("move-db", [PY, "-c", script], tmp_path, root) == 0
    assert detached.wait("move-db", 1, root, poll=0.05) == 7
    said = capsys.readouterr().out
    assert f"in {tmp_path}" in said and "exited 7" in said
    state = detached.read_state("move-db", root)
    assert state["code"] == 7 and state["ended"] >= state["started"]


def test_the_supervisor_leaves_the_sessions_job_and_does_without_where_refused(root, monkeypatch):
    """What ends a session's command ends its job object's members; only a breakaway is
    outside it, and a job that forbids one must not stop the command from starting."""
    seen = []

    def popen(argv, **kwargs):
        seen.append(kwargs["creationflags"])
        if len(seen) == 1:
            raise PermissionError("access denied")
        _write(root, "x", pid=os.getpid(), started=1.0, run=argv[argv.index("--run") + 1])

    monkeypatch.setattr(detached.subprocess, "Popen", popen)
    assert detached.start("x", ["cmd"], root, root) == 0
    assert seen[0] & detached.BREAKAWAY == detached.BREAKAWAY
    assert seen[1] == seen[0] & ~detached.BREAKAWAY


def test_a_name_still_running_is_not_started_twice(root, monkeypatch, capsys):
    """A session told its wait was stopped may start the command again beside the first."""
    _write(root, "x", pid=os.getpid(), started=1.0, run="a")
    monkeypatch.setattr(detached.subprocess, "Popen", lambda *a, **k: pytest.fail("started"))
    assert detached.start("x", ["cmd"], root, root) == 1
    assert "already running" in capsys.readouterr().err


def test_a_supervisor_that_never_reports_is_a_failed_start(root, monkeypatch, capsys):
    monkeypatch.setattr(detached.subprocess, "Popen", lambda *a, **k: None)
    monkeypatch.setattr(detached, "START_SECONDS", 0.1)
    assert detached.start("x", ["cmd"], root, root) == 1
    assert "did not start" in capsys.readouterr().err


def test_a_wait_says_still_running_lost_and_unknown_apart(root, monkeypatch, capsys):
    where = _write(root, "x", pid=os.getpid(), started=1.0, run="a")
    (where / detached.OUTPUT).write_text("halfway\n", encoding="utf-8")
    assert detached.wait("x", 0, root, poll=0.01) == detached.STILL_RUNNING
    assert "halfway" in capsys.readouterr().out
    monkeypatch.setattr(detached.sibling_pins, "pid_alive", lambda pid: False)
    assert detached.wait("x", 1, root, poll=0.01) == detached.LOST
    assert "may still be running" in capsys.readouterr().out
    assert detached.wait("never", 1, root, poll=0.01) == 2


def test_a_command_that_cannot_start_is_a_code_and_a_reason(root, tmp_path, capsys):
    where = detached.job_dir("x", root)
    where.mkdir(parents=True)
    assert detached.supervise(where, tmp_path, ["no-such-program-here"], "a") == 127
    assert detached.wait("x", 0, root) == 127
    assert "no-such-program-here" in capsys.readouterr().out


def test_the_pc_is_kept_from_idle_sleep_only_while_the_command_runs(root, tmp_path, monkeypatch):
    """ea817e79: a PC left alone goes to sleep under a command nobody is at the keyboard for."""
    events: list[object] = []
    monkeypatch.setattr(detached, "request_power", events.append)

    def run(*_args, **_kwargs):
        events.append("command")
        raise OSError("no such program")  # let go of on a failed start too

    monkeypatch.setattr(detached.subprocess, "run", run)
    where = detached.job_dir("x", root)
    where.mkdir(parents=True)
    detached.supervise(where, tmp_path, ["cmd"], "a")
    held = detached.ES_CONTINUOUS | detached.ES_SYSTEM_REQUIRED
    assert events == [held, "command", detached.ES_CONTINUOUS]


def test_a_power_request_asks_windows_and_no_other_system(monkeypatch):
    asked: list[int] = []
    kernel32 = SimpleNamespace(SetThreadExecutionState=lambda flags: asked.append(flags.value))
    windll = SimpleNamespace(kernel32=kernel32)
    monkeypatch.setattr(detached.ctypes, "windll", windll, raising=False)
    held = detached.ES_CONTINUOUS | detached.ES_SYSTEM_REQUIRED
    monkeypatch.setattr(detached.sys, "platform", "linux")
    detached.request_power(held)
    assert asked == []
    monkeypatch.setattr(detached.sys, "platform", "win32")
    with detached.keeping_awake():
        assert asked == [held]
    assert asked == [held, detached.ES_CONTINUOUS]


def test_running_is_a_live_supervisor_that_recorded_no_end():
    assert detached.running({"pid": os.getpid()})
    assert not detached.running({"pid": os.getpid(), "code": 0})
    assert not detached.running({})


def test_the_tail_is_the_end_of_the_output_and_empty_without_one(root):
    assert detached.tail("x", root) == ""
    where = _write(root, "x", pid=1)
    lines = [str(n) for n in range(detached.TAIL_LINES + 5)]
    (where / detached.OUTPUT).write_text("\n".join(lines), encoding="utf-8")
    assert detached.tail("x", root).splitlines() == lines[5:]


def test_a_wait_with_no_minutes_given_takes_the_default():
    args = detached.build_parser().parse_args(["wait", "x"])
    assert (args.name, args.minutes) == ("x", detached.WAIT_MINUTES)


def test_a_name_is_one_path_segment():
    for bad in ("../x", "a b", "", "A/b"):
        with pytest.raises(SystemExit):
            detached.main(["wait", bad])


def test_main_hands_the_command_over_whole(monkeypatch):
    got = []
    monkeypatch.setattr(detached, "start", lambda name, argv, cwd: got.append((name, argv)) or 0)
    assert detached.main(["start", "x", "--", "tool", "--flag", "--", "y"]) == 0
    assert got == [("x", ["tool", "--flag", "--", "y"])]
    with pytest.raises(SystemExit):
        detached.main(["start", "x"])


def test_the_command_line_starts_and_waits():
    done = subprocess.run(
        [PY, detached.__file__, "--help"], capture_output=True, text=True, check=False
    )
    assert done.returncode == 0 and "start" in done.stdout and "wait" in done.stdout


def test_a_wait_ends_before_the_pass_gives_up_on_its_session():
    assert _dt.timedelta(minutes=detached.WAIT_MINUTES) < fix_reports.TASK_HOLD


def test_the_rule_names_the_tool_and_what_a_stopped_wait_means():
    said = detached.rule("python")
    assert f'"{detached.Path(detached.__file__).resolve()}" start NAME -- COMMAND' in said
    assert "wait NAME with run_in_background" in said
    assert "never start it again" in said and str(detached.STILL_RUNNING) in said
