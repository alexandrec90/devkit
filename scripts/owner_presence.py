#!/usr/bin/env python3
"""Whether somebody is using this PC now, a controller or the TV included.

dd1fdc5a: on 2026-12-25 a robo QA session took three minutes without keyboard or mouse
for an empty room. The owner was on a controller at the TV: the session's tray notices
and its launch of a game disturbed them, and made the TV helper restart Steam Big
Picture. `GetLastInputInfo` sees neither a controller nor somebody watching, so this reads
four signs, and any one of them means the PC is in use:

- the keyboard or mouse moved within `STILL_MINUTES`;
- a controller has a button, trigger or stick held during the look (XInput, which is
  what an Xbox pad and Steam's emulated one answer);
- a program asks Windows to keep the display on, as a playing video does;
- a full-screen program is in front: a game, Steam Big Picture, a slideshow.

A sign that cannot be read counts as in use: the cost of a wrong "free" is the owner's
evening. A locked session is free, whatever is left running behind the lock.

    owner_presence.py                      # one look, a few seconds
    owner_presence.py --wait-minutes 120   # until the PC has been free for five minutes
    owner_presence.py --done               # give the desktop back

**A session told "free" has the desktop** (`desktop_lease.py`) until `--done`, or until
`desktop_lease.LOOK_MINUTES` after its last look; another session's look reads it as in
use meanwhile (110940cb). Only a Claude Code session takes it: a person's own look at a
prompt says who has it and holds nothing.

Exit 0 when the PC is free, 1 when it is in use (each sign printed). One look can fall
between two presses of a controller, so ask with `--wait-minutes` first. Input a session
sends itself reads as the owner's. `rule` is what a session is told about it: every robo QA
session (`robo_qa.brief`) and every after-merge task's (`after_merge.task_prompt`).

Stdlib only; off Windows there is nobody to disturb. Tested in `tests/test_owner_presence.py`.
"""

from __future__ import annotations

import argparse
import ctypes
import os
import sys
import time
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import desktop_lease
import notify

EXIT_FREE = 0
EXIT_IN_USE = 1

# What Claude Code sets in every command a session runs: who holds the desktop.
SESSION_ENV = "CLAUDE_CODE_SESSION_ID"

STILL_MINUTES = 15.0
# How long every look must come back free before a wait believes it, and the gap between
# two looks: someone browsing Big Picture pauses between presses.
FREE_SECONDS = 300.0
POLL_SECONDS = 5.0
# How long one look watches the controllers, and how often within it.
PAD_SECONDS = 3.0
PAD_POLL_SECONDS = 0.05

# XInput's own dead zones: a stick at rest never reads exactly zero.
STICK_DEAD_ZONE = 8689
TRIGGER_THRESHOLD = 30
PADS = 4

ES_DISPLAY_REQUIRED = 0x2
SYSTEM_EXECUTION_STATE = 16  # POWER_INFORMATION_LEVEL.SystemExecutionState

# QUERY_USER_NOTIFICATION_STATE
QUNS_NOT_PRESENT = 1  # locked, a screen saver, or another user's session in front
QUNS_FULL_SCREEN = frozenset({2, 3, 4})  # busy, Direct3D full screen, presentation

Sign = Callable[[], str]


REPO_ROOT = Path(__file__).resolve().parents[1]


def rule(python: str, left: str, root: Path = REPO_ROOT) -> str:
    """What a session nobody is watching is told about not disturbing the owner. `left`
    finishes the sentence on what it does with the steps an owner in the way left undone.

    Claude Code stops an idle session's background command on a PC short of memory, and
    says so rather than exiting: one session read that as an owner still there and queued
    its work again after 28 minutes (92eecdc0). The switch its notice names cannot be set
    in the launcher's environment, which a `claude --bg` session does not get, and its
    documentation says it does nothing on Windows. So the session starts the wait again."""
    tool = root / "scripts" / "owner_presence.py"
    return (
        "The owner may be at this PC, on a controller or watching the TV, and keyboard and "
        "mouse idle time shows neither. So before anything they would see or hear (a window, "
        "a notice, a sound, a game or program started, stopped or restarted, a display or "
        "audio setting), do first all that shows nothing, then run "
        f'"{python}" "{tool}" --wait-minutes 120 '
        "with run_in_background and end your turn. Exit 0 is free: go on, and run it again "
        "without --wait-minutes right before each later such step (input you sent yourself "
        "reads as theirs). It also gives you the desktop: other sessions are told it is in "
        f"use until {desktop_lease.LOOK_MINUTES:.0f} minutes after your last look, so right "
        "after your last such step run it with --done instead, which gives it back. A notice that the wait was stopped because the system is running "
        "low on memory is neither: it is no answer, and the wait is tiny, so run it again "
        "the same way with the minutes left of the 120, each time that happens. "
        f"Exit 1 is in use: do none of those steps, {left}"
    )


class _Gamepad(ctypes.Structure):
    _fields_ = [
        ("wButtons", ctypes.c_ushort),
        ("bLeftTrigger", ctypes.c_ubyte),
        ("bRightTrigger", ctypes.c_ubyte),
        ("sThumbLX", ctypes.c_short),
        ("sThumbLY", ctypes.c_short),
        ("sThumbRX", ctypes.c_short),
        ("sThumbRY", ctypes.c_short),
    ]


class _PadState(ctypes.Structure):
    _fields_ = [("dwPacketNumber", ctypes.c_uint32), ("Gamepad", _Gamepad)]


def pad_in_use(pad: _Gamepad) -> bool:
    """Whether anything on `pad` is held past where it rests."""
    sticks = (pad.sThumbLX, pad.sThumbLY, pad.sThumbRX, pad.sThumbRY)
    return bool(
        pad.wButtons
        or max(pad.bLeftTrigger, pad.bRightTrigger) > TRIGGER_THRESHOLD
        or any(abs(value) > STICK_DEAD_ZONE for value in sticks)
    )


def input_sign(idle: Callable[[], float] = notify.idle_seconds) -> str:
    still = idle()
    if still >= STILL_MINUTES * 60:
        return ""
    return f"the keyboard or mouse was used {still:.0f} s ago"


def read_pads() -> list[_Gamepad]:
    """Every connected controller's state now."""
    if sys.platform != "win32":
        return []
    xinput = ctypes.WinDLL("xinput1_4")
    found = []
    for index in range(PADS):
        state = _PadState()
        if xinput.XInputGetState(index, ctypes.byref(state)) == 0:
            found.append(state.Gamepad)
    return found


def controller_sign(
    pads: Callable[[], list[_Gamepad]] = read_pads,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    end = clock() + PAD_SECONDS
    while True:
        connected = pads()
        if any(pad_in_use(pad) for pad in connected):
            return "a controller is being used"
        # With none connected there is nothing to watch.
        if not connected or clock() >= end:
            return ""
        sleep(PAD_POLL_SECONDS)


def execution_state() -> int:
    """The `ES_*` flags every program's power requests add up to; needs no admin right,
    where `powercfg /requests` does."""
    if sys.platform != "win32":
        return 0
    flags = ctypes.c_uint32()
    status = ctypes.WinDLL("powrprof").CallNtPowerInformation(
        SYSTEM_EXECUTION_STATE, None, 0, ctypes.byref(flags), ctypes.sizeof(flags)
    )
    if status != 0:
        raise OSError(f"CallNtPowerInformation answered {status:#x}")
    return flags.value


def display_sign(state: Callable[[], int] = execution_state) -> str:
    if state() & ES_DISPLAY_REQUIRED:
        return "a program is keeping the display on, as a playing video does"
    return ""


def notification_state() -> int:
    """`SHQueryUserNotificationState`'s answer; 0 off Windows."""
    if sys.platform != "win32":
        return 0
    state = ctypes.c_int()
    result = ctypes.WinDLL("shell32").SHQueryUserNotificationState(ctypes.byref(state))
    if result != 0:
        raise OSError(f"SHQueryUserNotificationState answered {result & 0xFFFFFFFF:#x}")
    return state.value


def full_screen_sign(state: Callable[[], int] = notification_state) -> str:
    return "a full-screen program is in front" if state() in QUNS_FULL_SCREEN else ""


SIGNS: tuple[Sign, ...] = (input_sign, display_sign, full_screen_sign, controller_sign)


def in_use(
    signs: tuple[Sign, ...] = SIGNS, session: Callable[[], int] = notification_state
) -> list[str]:
    """Every sign that somebody is using this PC; empty when it is free."""
    if sys.platform != "win32" and signs is SIGNS:
        return []
    found = []
    try:
        if session() == QUNS_NOT_PRESENT:
            return []
    except (OSError, AttributeError) as exc:
        found.append(f"whether the session is locked could not be read: {exc}")
    for sign in signs:
        try:
            said = sign()
        except (OSError, AttributeError) as exc:
            said = f"{sign.__name__} could not be read: {exc}"
        if said:
            found.append(said)
    return found


def wait_until_free(
    minutes: float,
    look: Callable[[], list[str]] = in_use,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    take: Callable[[], list[str]] = list,
) -> list[str]:
    """Empty once every look for `FREE_SECONDS` came back free and `take` got the desktop
    (it answers who did instead, and the wait goes on); after `minutes` without that, the
    signs last seen."""
    start = clock()
    free_since: float | None = None
    last = ["the PC was not free for long enough to be sure"]
    while True:
        signs = look()
        now = clock()
        long_enough = free_since is not None and now - free_since >= FREE_SECONDS
        if not signs and long_enough:
            signs = take()
            if not signs:
                return []
        if signs:
            free_since, last = None, signs
        elif free_since is None:
            free_since = now
        if now - start >= minutes * 60:
            return last
        sleep(POLL_SECONDS)


def others(me: str, root: Path = REPO_ROOT) -> list[str]:
    """The sign that a session other than `me`, or a test run, has the desktop."""
    lease = desktop_lease.holder(root)
    return [str(lease)] if lease and lease.who != me else []


def claim(me: str, root: Path = REPO_ROOT) -> list[str]:
    """Take or renew the desktop for session `me`, or the sign of who has it. No session
    takes nothing."""
    if not me:
        return others(me, root)
    other = desktop_lease.take(me, Path.cwd().name, desktop_lease.LOOK_MINUTES, root)
    return [str(other)] if other else []


def ask(me: str, wait_minutes: float, root: Path = REPO_ROOT) -> list[str]:
    """Every sign against `me` going on, with the desktop `me`'s when there is none.

    One look by the holder renews its lease whatever it saw, since the input it sent
    itself reads as the owner's. A wait that ran out gives the desktop back: that session
    was told to do none of its steps."""
    if wait_minutes > 0:
        signs = wait_until_free(
            wait_minutes, lambda: in_use() + others(me, root), take=lambda: claim(me, root)
        )
        if signs and me:
            desktop_lease.release(me, root)
        return signs
    signs = in_use() + others(me, root)
    lease = desktop_lease.holder(root)
    if not signs or (lease and lease.who == me):
        signs += claim(me, root)
    return signs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Whether somebody is using this PC now.")
    parser.add_argument(
        "--wait-minutes",
        type=float,
        default=0.0,
        help="wait up to this long for the PC to be free; without it, look once",
    )
    parser.add_argument(
        "--done", action="store_true", help="give back the desktop this session was given"
    )
    args = parser.parse_args(argv)
    me = os.environ.get(SESSION_ENV, "")
    if args.done:
        gave = desktop_lease.release(me, REPO_ROOT)
        print("the desktop is given back" if gave else "this session did not have the desktop")
        return EXIT_FREE
    signs = ask(me, args.wait_minutes)
    if signs:
        print("in use: " + "; ".join(signs))
        return EXIT_IN_USE
    print("free: nobody is using this PC")
    return EXIT_FREE


if __name__ == "__main__":
    raise SystemExit(main())
