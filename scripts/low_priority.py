#!/usr/bin/env python3
"""Run this process, and everything it starts, behind whatever the person is doing.

The local test tiers run on the PC somebody works at, and a suite at normal priority
takes the CPU from the editor in front of them. Below-normal is inherited by every child
(Windows documents it for the below-normal and idle classes), so lowering the runner
lowers the pytest, the browser and the compiler under it, and an otherwise idle machine
runs them at full speed.

A load made on purpose (`under-load.py`) goes lower still (`lowest`).

The other way round, Task Scheduler starts every devkit job below normal, and what a job
starts to outlive it inherits that. So one that starts Docker Desktop goes back to
`normal` first: on 2026-12-25 three PCs' engines ran, or were being started, behind any
agent's test suite.

Stdlib only. Tested in `tests/test_low_priority.py`.
"""

from __future__ import annotations

import ctypes
import os
import sys

BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
NICE = 5
# Below every scheduled job too, which `lower` only ties with: for a load made on purpose.
IDLE_PRIORITY_CLASS = 0x00000040
LOWEST_NICE = 19
NORMAL_PRIORITY_CLASS = 0x00000020


def normal() -> bool:
    """Whether this process, and so what it starts from here on, now runs at normal
    priority. Windows only: elsewhere a process may not undo its own `nice`, and no
    scheduler lowered it."""
    return sys.platform == "win32" and _set(NORMAL_PRIORITY_CLASS, 0)


def lower() -> bool:
    """Whether this process now runs below normal. A refusal costs nothing but the
    courtesy, so it is an answer rather than an error."""
    return _set(BELOW_NORMAL_PRIORITY_CLASS, NICE)


def lowest() -> bool:
    """Whether this process now runs behind everything else on the machine."""
    return _set(IDLE_PRIORITY_CLASS, LOWEST_NICE)


def _set(windows_class: int, nice: int) -> bool:
    try:
        if sys.platform != "win32":
            os.nice(nice)
            return True
        kernel32 = ctypes.windll.kernel32
        # A pseudo-handle is pointer-sized: left to the default it is cut to 32 bits.
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        kernel32.SetPriorityClass.argtypes = (ctypes.c_void_p, ctypes.c_uint)
        own = kernel32.GetCurrentProcess()
        return bool(kernel32.SetPriorityClass(own, windows_class))
    except (AttributeError, OSError):
        return False
