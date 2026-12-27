"""`scripts/owner_presence.py`: somebody on a controller or watching the TV is present."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import owner_presence as op


class Clock:
    """Time that moves only when slept through."""

    def __init__(self) -> None:
        self.at = 0.0

    def now(self) -> float:
        return self.at

    def sleep(self, seconds: float) -> None:
        self.at += seconds


def test_input_sign_needs_the_whole_stillness():
    """dd1fdc5a: three still minutes were taken for an empty room."""
    assert "180 s ago" in op.input_sign(lambda: 180.0)
    assert op.input_sign(lambda: op.STILL_MINUTES * 60) == ""


@pytest.mark.parametrize(
    ("held", "used"),
    [
        ({}, False),
        ({"wButtons": 0x1000}, True),
        ({"bRightTrigger": 200}, True),
        ({"bLeftTrigger": op.TRIGGER_THRESHOLD}, False),
        ({"sThumbLX": -32768}, True),
        ({"sThumbRY": 3000}, False),
    ],
)
def test_pad_in_use_reads_past_the_dead_zones(held, used):
    assert op.pad_in_use(op._Gamepad(**held)) is used


def test_controller_sign_sees_a_press_partway_through_the_look():
    clock = Clock()

    def pads():
        return [op._Gamepad(wButtons=1 if clock.at > 1 else 0)]

    assert op.controller_sign(pads, clock.now, clock.sleep) == "a controller is being used"


def test_controller_sign_is_quiet_for_a_pad_left_on_the_sofa_and_for_none():
    clock = Clock()
    assert op.controller_sign(lambda: [op._Gamepad()], clock.now, clock.sleep) == ""
    assert clock.at >= op.PAD_SECONDS
    clock = Clock()
    assert op.controller_sign(lambda: [], clock.now, clock.sleep) == ""
    assert clock.at == 0, "nothing connected, nothing to watch"


def test_display_sign_is_a_program_keeping_the_display_on():
    assert "display on" in op.display_sign(lambda: 0x1 | op.ES_DISPLAY_REQUIRED)
    assert op.display_sign(lambda: 0x1) == "", "keeping only the system awake is a job's"


@pytest.mark.parametrize(("state", "used"), [(2, True), (3, True), (4, True), (5, False)])
def test_full_screen_sign(state, used):
    assert bool(op.full_screen_sign(lambda: state)) is used


def test_in_use_lists_every_sign_and_is_empty_when_there_is_none():
    signs = (lambda: "a film", lambda: "", lambda: "a pad")
    assert op.in_use(signs, lambda: 5) == ["a film", "a pad"]
    assert op.in_use((lambda: "",), lambda: 5) == []


def test_in_use_is_free_behind_a_lock():
    assert op.in_use((lambda: "a film",), lambda: op.QUNS_NOT_PRESENT) == []


def test_in_use_counts_a_sign_it_cannot_read():
    def broken():
        raise OSError("no such library")

    assert op.in_use((broken,), lambda: 5) == ["broken could not be read: no such library"]
    assert "locked could not be read" in op.in_use((lambda: "",), broken)[0]


def test_the_real_signs_can_all_be_read_here():
    """No stand-in: a wrong Win32 name or structure shows as "could not be read". Each
    reader answers "nothing" off Windows."""
    assert not [said for said in op.in_use() if "could not be read" in said]
    assert op.notification_state() >= 0
    assert op.execution_state() >= 0
    assert len(op.read_pads()) <= op.PADS


def test_wait_until_free_outlasts_a_pause_between_two_presses():
    clock = Clock()

    def look():
        return ["a pad"] if clock.at < 1000 and clock.at % 100 < 10 else []

    assert op.wait_until_free(60, look, clock.now, clock.sleep) == []
    assert clock.at >= 900 + op.FREE_SECONDS


def test_wait_until_free_gives_up_with_the_last_sign():
    clock = Clock()
    assert op.wait_until_free(10, lambda: ["a film"], clock.now, clock.sleep) == ["a film"]
    assert 600 <= clock.at < 700


def test_rule_names_this_script_and_ends_on_what_to_do_with_an_owner_there():
    said = op.rule("py.exe", "and queue them.")
    assert f'"py.exe" "{Path(op.__file__).resolve()}" --wait-minutes 120' in said
    assert said.endswith("do none of those steps, and queue them.")


def test_rule_has_a_wait_stopped_for_memory_started_again_for_what_is_left():
    """92eecdc0: Claude Code stopped a session's wait after 28 minutes, "because the system
    is running low on memory". The rule named exits 0 and 1 alone, so the session took it
    for an owner still there and queued its work again."""
    said = op.rule("py.exe", "and queue them.")
    assert "stopped because the system is running low on memory" in said
    assert "it is no answer" in said
    assert "with the minutes left of the 120" in said
    assert said.index("low on memory") < said.index("Exit 1 is in use")


def test_main_exits_by_what_it_found_and_gives_the_desktop_back(monkeypatch, capsys):
    calls = []

    def ask(me, minutes):
        calls.append((me, minutes))
        return ["a film", "a pad"] if not minutes else []

    monkeypatch.setenv(op.SESSION_ENV, "me")
    monkeypatch.setattr(op, "ask", ask)
    assert op.main([]) == op.EXIT_IN_USE
    assert "in use: a film; a pad" in capsys.readouterr().out
    assert op.main(["--wait-minutes", "5"]) == op.EXIT_FREE
    assert "free" in capsys.readouterr().out
    assert calls == [("me", 0.0), ("me", 5.0)]
    monkeypatch.setattr(op.desktop_lease, "release", lambda me, _root: me == "me")
    assert op.main(["--done"]) == op.EXIT_FREE
    assert "given back" in capsys.readouterr().out


# --- one session at a time (110940cb) -------------------------------------------------------


@pytest.fixture
def nobody(monkeypatch):
    monkeypatch.setattr(op, "in_use", list)


def test_the_second_session_to_ask_is_told_the_desktop_is_taken(tmp_path, nobody):
    """110940cb: an after-merge task and robo QA were told "free" within a minute."""
    assert op.ask("task", 0, tmp_path) == []
    (sign,) = op.ask("qa", 0, tmp_path)
    assert "has the desktop" in sign
    assert op.others("task", tmp_path) == []
    op.desktop_lease.release("task", tmp_path)
    assert op.ask("qa", 0, tmp_path) == []


def test_a_look_renews_its_own_desktop_whatever_it_saw_and_takes_none_in_use(tmp_path, monkeypatch):
    monkeypatch.setattr(op, "in_use", lambda: ["the keyboard"])
    assert op.ask("qa", 0, tmp_path) == ["the keyboard"]
    assert op.desktop_lease.holder(tmp_path) is None
    op.desktop_lease.take("qa", "qa", 1, tmp_path)
    before = op.desktop_lease.holder(tmp_path).until
    assert op.ask("qa", 0, tmp_path) == ["the keyboard"]
    assert op.desktop_lease.holder(tmp_path).until > before


def test_a_look_outside_a_session_says_who_has_it_and_takes_nothing(tmp_path, nobody):
    assert op.ask("", 0, tmp_path) == []
    assert op.desktop_lease.holder(tmp_path) is None
    op.claim("qa", tmp_path)
    assert op.claim("", tmp_path) == op.ask("", 0, tmp_path) != []


def test_a_wait_that_loses_the_desktop_at_the_end_goes_on_waiting():
    clock = Clock()
    answers = [["another session has the desktop"], []]
    took = op.wait_until_free(60, list, clock.now, clock.sleep, take=lambda: answers.pop(0))
    assert took == [] and answers == []
    assert clock.at >= 2 * op.FREE_SECONDS


def test_a_wait_that_ran_out_gives_the_desktop_back(tmp_path, monkeypatch, nobody):
    op.claim("qa", tmp_path)
    monkeypatch.setattr(op, "wait_until_free", lambda *_a, **_k: ["a film"])
    assert op.ask("qa", 120, tmp_path) == ["a film"]
    assert op.desktop_lease.holder(tmp_path) is None


def test_rule_has_the_desktop_given_back():
    said = op.rule("py.exe", "and queue them.")
    assert "with --done" in said
    assert f"{op.desktop_lease.LOOK_MINUTES:.0f} minutes after your last look" in said
