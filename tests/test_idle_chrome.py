"""`scripts/idle_chrome.py`: which Chrome is a leftover, and which is somebody's.

What `reap-stale.py` does with the answer is `tests/test_reap_stale.py`'s.
"""

from __future__ import annotations

import sys

import pytest
from support import load_script

idle = load_script("scripts/idle_chrome.py")
P = idle.reap_machine.Process

NOW = 1_800_000_000.0
OLD = NOW - 3600
EXE = r'"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"'


def chrome(pid=5, flags="--source-shortcut-location=taskbar", created=OLD):
    return P(pid, 1, "chrome", f"{EXE} {flags}", created=created)


# --- candidates -----------------------------------------------------------------------


def test_the_browser_is_a_candidate_and_its_children_are_not():
    table = [chrome(), P(6, 5, "chrome", f"{EXE} --type=renderer", created=OLD)]
    assert [row.pid for row in idle.browsers(table, NOW)] == [5]


def test_a_chrome_started_hidden_at_sign_in_is_one_too():
    assert idle.browsers([chrome(flags="--no-startup-window /prefetch:5")], NOW)


@pytest.mark.parametrize(
    "flags",
    [
        r"--user-data-dir=C:\scraper\profile",
        "--headless=new",
        "--remote-debugging-port=9222",
        "--remote-debugging-pipe",
    ],
)
def test_one_a_program_drives_is_never_a_candidate(flags):
    assert idle.browsers([chrome(flags=flags)], NOW) == []


def test_one_that_may_still_be_starting_or_cannot_be_read_is_not_one():
    young = chrome(created=NOW - idle.MIN_AGE_SECONDS + 1)
    unknown_age = chrome(created=0.0)
    unreadable = P(5, 1, "chrome", "", created=OLD)
    other = P(5, 1, "msedge", "msedge.exe", created=OLD)
    assert idle.browsers([young, unknown_age, unreadable, other], NOW) == []


# --- verdicts -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("windows", "said"),
    [
        ({5: True}, ""),
        ({5: False}, idle.WINDOWLESS),
        ({9: True}, idle.UNSEEN),  # another desktop's, as over SSH
        (None, idle.UNSEEN),
    ],
)
def test_no_window_showing_is_the_whole_test(windows, said):
    assert idle.verdict(chrome(), windows) == said


def look(rows, *answers):
    """`leftovers`, each look answered in turn; and how long it paused."""
    paused = []
    left = list(answers)
    return idle.leftovers(rows, lambda: left.pop(0), paused.append), paused


def test_a_windowless_one_is_looked_at_twice():
    row = chrome()
    found, paused = look([row], {5: False}, {5: False})
    assert found == [(row, idle.WINDOWLESS)]
    assert paused == [idle.SECOND_LOOK_SECONDS]


def test_one_whose_window_came_back_is_left():
    assert look([chrome()], {5: False}, {5: True})[0] == []


def test_a_second_look_that_fails_says_so():
    assert look([chrome()], {5: False}, None)[0][0][1] == idle.UNSEEN


def test_nothing_to_doubt_costs_no_wait():
    assert look([chrome()], {5: True}) == ([], [])
    assert look([]) == ([], [])
    row = chrome()
    assert look([row], None) == ([(row, idle.UNSEEN)], [])


# --- the machine ----------------------------------------------------------------------


def test_no_machine_has_no_windows():
    assert idle.no_windows() is None


def test_elsewhere_the_windows_are_unknown(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    assert idle.read_windows() is None


def test_this_machine_can_be_asked():
    """The real `user32` on Windows, where a wrong signature fails; nothing elsewhere."""
    seen = idle.read_windows()
    assert (seen is None) == (sys.platform != "win32")
    assert all(type(shows) is bool for shows in (seen or {}).values())


def fake_user32(windows, answers=1):
    """`user32` over `(window, pid, shows)` rows; the callback runs as Windows runs it."""

    class Call:
        def __init__(self, body):
            self.body = body

        def __call__(self, *args):
            return self.body(*args)

    def enumerate_windows(callback, _param):
        assert all(callback(window, 0) for window, _pid, _shows in windows)
        return answers

    def owner(window, pid):
        pid._obj.value = next(owner for each, owner, _ in windows if each == window)
        return 1

    class User32:
        EnumWindows = Call(enumerate_windows)
        GetWindowThreadProcessId = Call(owner)
        IsWindowVisible = Call(
            lambda window: next(shows for each, _, shows in windows if each == window)
        )

    return User32()


@pytest.mark.parametrize(("answers", "expected"), [(1, {5: True, 7: False}), (0, None)])
def test_a_process_shows_when_any_of_its_windows_does(monkeypatch, answers, expected):
    monkeypatch.setattr(sys, "platform", "win32")
    user32 = fake_user32([(1, 5, 0), (2, 5, 1), (3, 5, 0), (4, 7, 0)], answers)
    monkeypatch.setattr(idle.ctypes, "WinDLL", lambda *_a, **_k: user32, raising=False)
    monkeypatch.setattr(idle.ctypes, "WINFUNCTYPE", lambda *_a: lambda body: body, raising=False)
    assert idle.read_windows() == expected
