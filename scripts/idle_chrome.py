#!/usr/bin/env python3
"""A Chrome left running after its last window closed, for `reap-stale.py` to end.

Closing Chrome's last window does not always end it. On desktop-ml5f3pj on 2026-12-29 one
ran for hours with no window, thirteen processes on a 16 GB PC, with Chrome's own
"continue running background apps" setting off. What held it was never found, so there is
no setting to change, and ending such a Chrome is left to the job that ends leftovers.

**No window is the whole test, because it is what makes ending one harmless**: there is no
tab to lose. A minimised window, or one on another virtual desktop, is still a window.

**Only the person's own Chrome.** One started with its own profile, headless or with a
debugging port is driven by a program, such as a scraper, and is never a candidate.

**Unknown is busy**, as in `reap_machine`. Windows shows a process only the windows of its
own desktop, so over SSH every Chrome looks windowless. But a running Chrome always owns
hidden windows: seeing none at all means this is not its desktop, and it is kept.

Stdlib only. It spawns nothing. Tested in `tests/test_idle_chrome.py`.
"""

from __future__ import annotations

import ctypes
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import reap_machine

# Every process that owns a window on this desktop, and whether any of its windows shows.
# None when that could not be read.
Windows = Mapping[int, bool]
WindowReader = Callable[[], "Windows | None"]

# `--type=` marks the browser's own children, which go with it.
NOT_THE_PERSONS = re.compile(r"--(type|user-data-dir|headless|remote-debugging-\w+)\b")

# A Chrome still starting has no window yet.
MIN_AGE_SECONDS = 10 * 60
# Between the two looks a verdict needs: one window closing as the next opens is no leftover.
SECOND_LOOK_SECONDS = 20.0

UNSEEN = "its windows cannot be seen from here"
WINDOWLESS = "no window open"


def no_windows() -> None:
    """The reader of a table with no machine behind it."""
    return None


def read_windows() -> Windows | None:
    """What `EnumWindows` says of this desktop."""
    if sys.platform != "win32":
        return None
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [callback, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    found: dict[int, bool] = {}

    def each(window: int, _param: int) -> bool:
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(window, ctypes.byref(pid))
        shows = bool(user32.IsWindowVisible(window))
        found[pid.value] = found.get(pid.value, False) or shows
        return True

    return found if user32.EnumWindows(callback(each), 0) else None


def browsers(table: Sequence[reap_machine.Process], now: float) -> list[reap_machine.Process]:
    """The person's own Chromes, the top of each tree, old enough to have a window. An
    unknown start time or an unreadable command line is not a candidate."""
    return [
        row
        for row in table
        if row.name == "chrome"
        and row.cmdline.strip()
        and not NOT_THE_PERSONS.search(row.cmdline)
        and row.created > 0
        and now - row.created >= MIN_AGE_SECONDS
    ]


def verdict(row: reap_machine.Process, windows: Windows | None) -> str:
    """`WINDOWLESS`, `UNSEEN`, or "" for a Chrome somebody has open."""
    if windows is None or row.pid not in windows:
        return UNSEEN
    return "" if windows[row.pid] else WINDOWLESS


def leftovers(
    rows: Sequence[reap_machine.Process], read: WindowReader, pause: Callable[[float], None]
) -> list[tuple[reap_machine.Process, str]]:
    """Each of `rows` nobody has open, and its verdict. A windowless one is looked at twice."""
    if not rows:
        return []
    first = read()
    judged = [(row, said) for row in rows if (said := verdict(row, first))]
    if not any(said == WINDOWLESS for _row, said in judged):
        return judged
    pause(SECOND_LOOK_SECONDS)
    second = read()
    return [(row, said) for row, _first in judged if (said := verdict(row, second))]
