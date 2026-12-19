"""What devkit's resident jobs share: a supervisor that hands over to merged code at once.

A resident job -- the dashboard gateway (`dashboards.py`), the alert listener
(`notify-listen.py`) -- starts at logon and runs until sign-out, under a task whose
15-minute repetition restarts it if it dies. It also stops itself once a merge replaces
its own code, so it does not run yesterday's code all day. Until 2026-12-18 that stop
waited for the task's next fire, and every dashboard port stayed closed for up to 15
minutes after each such merge.

So what the task runs is only a supervisor (`supervise`): the job proper runs as its
child, and a child that exits `RESTART_EXIT`, meaning "merged code replaced me", is
started again at once from the same file, which by then holds the merged code. Any other
exit ends the supervisor too, and the task's repetition starts another as before. The
supervisor's own code is this loop and nothing else, because it is the one part a merge
cannot refresh before the next logon.

`die_with_me` puts the supervisor in a Windows job object, so `schtasks /End` and
sign-out take the child, and everything the child started, down with it.
`restart_gaps` reads back off a job's log how long each handover left it down, for an
acceptance check (`checks/dashboard-restart-gap.toml`).

Tested in `tests/test_resident.py`.
"""

from __future__ import annotations

import datetime as _dt
import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sweep

# The exit code of a child that stopped for merged code (EX_TEMPFAIL).
RESTART_EXIT = 75
# A child asking to be replaced sooner than this after it started is not reading merged
# code, it is looping: the supervisor stops and leaves the restart to the task's next fire.
MIN_CHILD_SECONDS = 60

NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)
WINDOWS = os.name == "nt"


def child_argv(script: Path, verb: str) -> list[str]:
    """`script` run with `verb` under the console interpreter (`sweep.console_python`,
    never the task's `pythonw`, which would give the child's children visible windows)."""
    return [sweep.console_python(), str(script), verb]


def spawn_windowless(argv: Sequence[str]) -> subprocess.Popen:
    """Start one child with its console hidden."""
    return subprocess.Popen(list(argv), creationflags=NO_WINDOW)


def supervise(
    name: str,
    log: Callable[[str], None],
    argv: Sequence[str],
    spawn: Callable[[Sequence[str]], subprocess.Popen] = spawn_windowless,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """Run `argv` as a child, again at once whenever it exits `RESTART_EXIT`; the
    child's exit code once it exits any other way (module docstring)."""
    while True:
        started = clock()
        child = spawn(argv)
        try:
            code = child.wait()
        finally:
            if child.poll() is None:  # this process is being stopped: take the child too
                child.terminate()
        if code != RESTART_EXIT:
            log(f"{name} exited {code}; the task's next fire starts another")
            return code
        lived = clock() - started
        if lived < MIN_CHILD_SECONDS:
            log(f"{name} asked to restart after {lived:.0f}s; leaving it to the task")
            return code
        log(f"starting the merged {name}")


def restart_gaps(
    lines: Iterable[str],
    now: _dt.datetime,
    handover: str,
    resumed: Callable[[str], bool],
) -> list[float]:
    """Seconds a job was down across each handover in its log `lines`: from the line
    reading `handover` to the next line `resumed` accepts, or to `now` when none has
    yet. A line is `<iso stamp> <text>`; any other is skipped. Pure."""
    gaps: list[float] = []
    since: _dt.datetime | None = None
    for line in lines:
        stamp, _, text = line.partition(" ")
        try:
            when = _dt.datetime.fromisoformat(stamp)
        except ValueError:
            continue
        if text == handover:
            since = when
        elif since is not None and resumed(text):
            gaps.append((when - since).total_seconds())
            since = None
    if since is not None:
        gaps.append((now - since).total_seconds())
    return gaps


def gap_lines(
    path: Path,
    now: _dt.datetime,
    handover: str,
    resumed: Callable[[str], bool],
    prefix: str = "",
) -> list[str]:
    """The handovers in the log at `path`, as the `name = value` lines an acceptance
    check reads: how many, and the longest gap. A missing log has none."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        text = ""
    gaps = restart_gaps(text.splitlines(), now, handover, resumed)
    return [
        f"{prefix}restarts = {len(gaps)}",
        f"{prefix}longest_gap_seconds = {max(gaps, default=0):.0f}",
    ]


def die_with_me() -> str:
    """Put this process in a job that kills every child when it ends. "" or why not.

    A resident job ends at sign-out, or by `schtasks /End`, with no chance to stop what
    it started; without this, each child would run on until a reboot. Children join the
    job as they are created, so this runs once, before any spawn.
    """
    if not WINDOWS:
        return ""
    if sys.platform != "win32":  # also what tells mypy `WinDLL` exists below
        return ""
    import ctypes
    from ctypes import wintypes

    class BasicLimit(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class IoCounters(ctypes.Structure):
        _fields_ = [
            (name, ctypes.c_uint64)
            for name in ("Read", "Write", "Other", "ReadBytes", "WriteBytes", "OtherBytes")
        ]

    class ExtendedLimit(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", BasicLimit),
            ("IoInfo", IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    job_object_extended_limit_information = 9
    job_object_limit_kill_on_job_close = 0x2000
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        return f"CreateJobObject failed ({ctypes.get_last_error()})"
    info = ExtendedLimit()
    info.BasicLimitInformation.LimitFlags = job_object_limit_kill_on_job_close
    if not kernel32.SetInformationJobObject(
        job, job_object_extended_limit_information, ctypes.byref(info), ctypes.sizeof(info)
    ):
        return f"SetInformationJobObject failed ({ctypes.get_last_error()})"
    if not kernel32.AssignProcessToJobObject(job, kernel32.GetCurrentProcess()):
        return f"AssignProcessToJobObject failed ({ctypes.get_last_error()})"
    # The handle is deliberately never closed: closing it is what kills the children,
    # and the process ending closes it.
    _JOB.append(job)
    return ""


_JOB: list[object] = []
