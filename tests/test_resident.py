"""Tests for `resident.py`: the supervisor that hands a resident job over to merged code.

No real child is started: the spawn and the clock are injected.
"""

from __future__ import annotations

import datetime as _dt

import pytest
from support import load_script

resident = load_script("scripts/resident.py")


class Child:
    """A child process that exits with `code` when waited on."""

    def __init__(self, code: int):
        self.code = code
        self.terminated = False

    def wait(self) -> int:
        return self.code

    def poll(self) -> int | None:
        return self.code

    def terminate(self) -> None:
        self.terminated = True


def test_supervise_starts_the_merged_child_at_once_and_stops_on_any_other_exit():
    lines: list[str] = []
    codes = iter([resident.RESTART_EXIT, resident.RESTART_EXIT, 3])
    spawned: list[list[str]] = []
    times = iter(range(0, 10_000, 100))  # each child lives 100 s

    def spawn(argv):
        spawned.append(list(argv))
        return Child(next(codes))

    argv = ["py", "d.py", "gateway"]
    assert resident.supervise("gateway", lines.append, argv, spawn, lambda: next(times)) == 3
    assert spawned == [argv] * 3
    assert lines.count("starting the merged gateway") == 2
    assert lines[-1] == "gateway exited 3; the task's next fire starts another"


def test_supervise_ends_with_a_child_that_has_nothing_to_do():
    lines: list[str] = []
    code = resident.supervise("listener", lines.append, ["l"], lambda argv: Child(0), lambda: 0.0)
    assert code == 0
    assert lines == ["listener exited 0; the task's next fire starts another"]


def test_supervise_leaves_a_child_that_restarts_at_once_to_the_task():
    lines: list[str] = []
    spawned: list[Child] = []

    def spawn(argv):
        spawned.append(Child(resident.RESTART_EXIT))
        return spawned[-1]

    code = resident.supervise("gateway", lines.append, ["g"], spawn, lambda: 0.0)
    assert code == resident.RESTART_EXIT and len(spawned) == 1
    assert "leaving it to the task" in lines[-1]


def test_supervise_takes_the_child_down_with_it():
    class Hung(Child):
        def wait(self) -> int:
            raise KeyboardInterrupt

        def poll(self) -> int | None:
            return None

    child = Hung(0)
    with pytest.raises(KeyboardInterrupt):
        resident.supervise("gateway", [].append, ["g"], lambda argv: child)
    assert child.terminated


def test_child_argv_runs_the_script_under_the_console_interpreter(tmp_path):
    script = tmp_path / "job.py"
    argv = resident.child_argv(script, "listen")
    assert argv == [resident.sweep.console_python(), str(script), "listen"]


def test_spawn_windowless_starts_the_argv_with_its_console_hidden(monkeypatch):
    seen: list[tuple[list[str], dict]] = []
    monkeypatch.setattr(resident.subprocess, "Popen", lambda argv, **kw: seen.append((argv, kw)))
    resident.spawn_windowless(("py", "gateway"))
    assert seen == [(["py", "gateway"], {"creationflags": resident.NO_WINDOW})]


HANDOVER = "handing over"
HANDED = f"2026-12-18T22:04:14-05:00 {HANDOVER}"


def back(text: str) -> bool:
    return text.startswith("up")


def test_restart_gaps_runs_from_each_handover_to_the_first_line_saying_it_is_back():
    now = _dt.datetime.fromisoformat("2026-12-18T23:00:00-05:00")
    lines = [
        "2026-12-18T18:45:04-05:00 up first",
        HANDED,
        "2026-12-18T22:04:14-05:00 stopped",
        "not a log line",
        "2026-12-18T22:04:17-05:00 up again",
        "2026-12-18T22:04:18-05:00 up and more",
        "2026-12-18T22:30:00-05:00 handing over",
        "2026-12-18T22:30:01-05:00 up",
    ]
    assert resident.restart_gaps(lines, now, HANDOVER, back) == [3.0, 1.0]
    assert resident.restart_gaps([], now, HANDOVER, back) == []


def test_restart_gaps_counts_a_handover_nothing_answered_up_to_now():
    now = _dt.datetime.fromisoformat("2026-12-18T22:15:00-05:00")
    assert resident.restart_gaps([HANDED], now, HANDOVER, back) == [646.0]


def test_gap_lines_reads_the_log_and_a_missing_one_as_no_restarts(tmp_path):
    now = _dt.datetime.fromisoformat("2026-12-18T22:15:00-05:00")
    missing = resident.gap_lines(tmp_path / "absent.log", now, HANDOVER, back)
    assert missing == ["restarts = 0", "longest_gap_seconds = 0"]
    log = tmp_path / "job.log"
    log.write_text(f"{HANDED}\n2026-12-18T22:04:44-05:00 up\n", encoding="utf-8")
    assert resident.gap_lines(log, now, HANDOVER, back, "x_") == [
        "x_restarts = 1",
        "x_longest_gap_seconds = 30",
    ]


def test_die_with_me_is_a_no_op_off_windows(monkeypatch):
    monkeypatch.setattr(resident, "WINDOWS", False)
    assert resident.die_with_me() == ""
