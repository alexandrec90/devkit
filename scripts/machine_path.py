#!/usr/bin/env python3
"""This PC's machine PATH, and whether a quote left open in it hides a tool from `cmd.exe`;
`with_registry`, which puts back on a process's PATH what the registry holds now, and
`refresh`, which does it to this process; and `linked_folder`, for a tool PATH reaches only
through a link an SSH login cannot follow.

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

import ntpath
import os
import shutil
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sweep

ENVIRONMENT_KEY = r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"
USER_KEY = "Environment"


def _registry_path(machine: bool) -> str | None:
    if sys.platform != "win32":
        return None
    import winreg

    hive, name = (
        (winreg.HKEY_LOCAL_MACHINE, ENVIRONMENT_KEY)
        if machine
        else (winreg.HKEY_CURRENT_USER, USER_KEY)
    )
    try:
        with winreg.OpenKey(hive, name) as key:
            value, _kind = winreg.QueryValueEx(key, "Path")
    except OSError:
        return None
    return value if isinstance(value, str) else None


def machine_path() -> str | None:
    """The machine PATH as the registry holds it now; None where it cannot be read."""
    return _registry_path(machine=True)


def user_path() -> str | None:
    """The user's own PATH as the registry holds it now; None where it cannot be read."""
    return _registry_path(machine=False)


def with_registry(
    path: str,
    read: Sequence[Callable[[], str | None]] = (),
    expand: Callable[[str], str] = os.path.expandvars,
) -> str:
    """`path`, a Windows PATH value, with every entry the registry's machine and user PATH
    hold now and it lacks appended, in their order: a long-running or scheduled process
    keeps the PATH it started with, so a tool installed or put back since is not on it.

    photolab's Local E2E at 2026-12-18 23:03 ran with neither node's nor Docker's machine
    entry on PATH, both there in the registry, and was filed red against the project on
    `npm` and `docker` not found (291ad399). Entries are `%VAR%`-expanded, as the
    registry's REG_EXPAND_SZ value is; what `path` already holds keeps its place."""
    entries = [entry for entry in path.split(";") if entry]
    seen = {entry.rstrip("\\").lower() for entry in entries}
    for reader in read or (machine_path, user_path):
        for raw in (reader() or "").split(";"):
            entry = expand(raw.strip().strip('"'))
            if entry and entry.rstrip("\\").lower() not in seen:
                seen.add(entry.rstrip("\\").lower())
                entries.append(entry)
    return ";".join(entries)


def refresh(windows: bool = os.name == "nt") -> None:
    """This process's own PATH, and so every later child's, with `with_registry` applied;
    a no-op off Windows. For a job that runs for days: a uv moved from pip to winget while
    the dashboard gateway ran left it with no uv to start a dashboard by (09c9f29e)."""
    if not windows:
        return
    held = os.environ.get("PATH", "")
    merged = with_registry(held, (machine_path, user_path))
    if merged != held:
        os.environ["PATH"] = merged


def linked_folder(
    tool: str,
    path: str,
    readlink: Callable[[str], str] = os.readlink,
    is_file: Callable[[str], bool] = os.path.isfile,
) -> str:
    """The folder holding the real `tool`.exe when the first one on `path`, a Windows PATH
    value, is a symbolic link or its PATH entry is one; "" when it is a file of its own or
    there is none.

    winget puts a portable tool on PATH as a link in `WinGet\\Links`; nvm puts Node there
    through `.nodejs`, a junction to the folder of its shims. A link an unelevated user made
    is one an SSH login refuses to follow (WinError 448, "untrusted mount point"), so there
    the tool reads as not installed (8fa5ca07, #1240). Reading where a link points is not
    following it, so this answers the same in both logins."""

    def points_to(link: str, folder: str) -> str:
        try:
            target = readlink(link)
        except (OSError, ValueError):  # absent, or no link
            return ""
        return ntpath.normpath(ntpath.join(folder, target.removeprefix("\\\\?\\")))

    for raw in path.split(";"):
        folder = os.path.expandvars(raw.strip().strip('"'))
        if not folder:
            continue
        candidate = ntpath.join(folder, f"{tool}.exe")
        if program := points_to(candidate, folder):
            return ntpath.dirname(program)
        behind = points_to(folder, folder)
        if behind and is_file(ntpath.join(behind, f"{tool}.exe")):
            return behind
        if is_file(candidate):
            return ""
    return ""


def holds(path: str, folder: str) -> bool:
    """Whether `folder` is an entry of `path`, a Windows PATH value, however it is spelled."""
    wanted = folder.rstrip("\\").lower()
    entries = (os.path.expandvars(raw.strip().strip('"')) for raw in path.split(";"))
    return any(entry.rstrip("\\").lower() == wanted for entry in entries if entry)


def is_open(path: str | None) -> bool:
    """`path` leaves a quote open, which is `sweep.closed_path`'s to judge."""
    env = {"PATH": path or ""}
    return sweep.closed_path(env, windows=True) is not env


def hides(tool: str, read: Callable[[], str | None] | None = None) -> bool:
    """`cmd.exe` cannot find `tool` here only because of the open quote: the PC has it. A
    tool it truly lacks is still a gap, whatever PATH looks like."""
    return bool(tool) and is_open((read or machine_path)()) and shutil.which(tool) is not None
