#!/usr/bin/env python3
"""This PC's machine PATH, and whether a quote left open in it hides a tool from `cmd.exe`.

With a double quote open, `cmd.exe` finds no program on PATH at all and `gh` finds no git
listed after it, while Python, Git Bash and PowerShell go on finding every one.
`sweep.closed_path` shields devkit's own commands and `log-wrap.py` every job it runs;
nothing shields a session's. `fix_machine_path.py` files the quote as a person's step, and
`session_friction.py` asks `hides` so as not to file each command that met it. Apart from
the first because `fix_loop` imports the second, which the first's own imports would close
into a cycle.

Read from the registry, not `os.environ`: a process keeps the PATH it started with, so a
resident job's would go on saying "open" after the quote was gone.

Tested in `tests/test_machine_path.py`.
"""

from __future__ import annotations

import shutil
import sys
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sweep

ENVIRONMENT_KEY = r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"


def machine_path() -> str | None:
    """The machine PATH as the registry holds it now; None where it cannot be read."""
    if sys.platform != "win32":
        return None
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, ENVIRONMENT_KEY) as key:
            value, _kind = winreg.QueryValueEx(key, "Path")
    except OSError:
        return None
    return value if isinstance(value, str) else None


def is_open(path: str | None) -> bool:
    """`path` leaves a quote open, which is `sweep.closed_path`'s to judge."""
    env = {"PATH": path or ""}
    return sweep.closed_path(env, windows=True) is not env


def hides(tool: str, read: Callable[[], str | None] | None = None) -> bool:
    """`cmd.exe` cannot find `tool` here only because of the open quote: the PC has it. A
    tool it truly lacks is still a gap, whatever PATH looks like."""
    return bool(tool) and is_open((read or machine_path)()) and shutil.which(tool) is not None
