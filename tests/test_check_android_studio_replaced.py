"""checks/android_studio_replaced.py: whether the worker replaced Android Studio, and what it
must not call a success or a failure."""

from __future__ import annotations

from pathlib import Path

import acceptance as ac
import pytest
from support import load_script

check = load_script("checks/android_studio_replaced.py")

CHECK = Path(__file__).resolve().parents[1] / ac.CHECKS_DIR / "android-studio-replaced.toml"
VERB = "upgrade-machine-apps:"
MOVED = "Google.AndroidStudio 2025.2 -> 2026.2.3.7"
OLD_WORKER = f"2026-12-27T17:36:46Z {VERB} FAILED (exit 0x8a150114) {MOVED}"
UPGRADED = f"2026-12-28T10:05:11Z {VERB} upgraded {MOVED}"
LEFT_OFF = (
    f"2026-12-28T10:05:11Z {VERB} FAILED (exit 0x1, the old one is off: install "
    f"Google.AndroidStudio again) {MOVED}"
)
STILL_THERE = (
    f"2026-12-28T10:05:11Z {VERB} FAILED (exit 0x1 taking the old one off, still there) {MOVED}"
)
HELD = f"2026-12-28T10:05:11Z {VERB} held Google.AndroidStudio: studio64.exe is running"
WAITING = {"replaced": 0, "failed": 0, "gone": 0, "owner_files_missing": 0}


def answer(*log: str, installed: str = "2025.2", folders: str = "settings sdk .android") -> str:
    said = {"log": "\r\n".join(log), "installed": installed, "folders": folders, "end": ""}
    return "".join(f"== {name}\r\n{text}\r\n" for name, text in said.items())


@pytest.mark.parametrize(
    ("said", "changed"),
    [
        (answer(OLD_WORKER), {}),
        (answer(OLD_WORKER, HELD), {}),
        (answer(OLD_WORKER, UPGRADED, installed="2026.2"), {"replaced": 1}),
        (answer(UPGRADED, installed="2026.2.3.7"), {"replaced": 1}),
        # Logged as done, and the old one is what Windows still has.
        (answer(UPGRADED), {}),
        (answer(UPGRADED, installed=""), {"gone": 1}),
        (answer(LEFT_OFF, installed=""), {"failed": 1, "gone": 1}),
        (answer(STILL_THERE), {"failed": 1}),
        # A later run put it right.
        (answer(LEFT_OFF, UPGRADED, installed="2026.2"), {"replaced": 1}),
        # Between the two steps nothing is logged yet.
        (answer(OLD_WORKER, installed=""), {}),
        (
            answer(UPGRADED, installed="2026.2", folders="sdk"),
            {"replaced": 1, "owner_files_missing": 2},
        ),
    ],
)
def test_what_each_outcome_reads_as(said, changed):
    assert check.measure(said)[1] == {**WAITING, **changed}


def test_a_pc_that_is_off_waits_and_one_that_cannot_be_read_fails(monkeypatch, capsys):
    def off(*_args):
        raise check.Off("Connection timed out")

    monkeypatch.setattr(check, "ask", off)
    assert check.main(["pc"]) == 0
    assert "pc is off" in (said := capsys.readouterr().out)
    assert all(f"{name} = 0" in said for name in WAITING)

    monkeypatch.setattr(check, "ask", lambda *_args: "== log\n")
    assert check.main(["pc"]) == 1
    assert "could not be read" in capsys.readouterr().out


def test_the_check_bounds_every_reading_and_waits_only_for_the_replacement():
    parsed = ac.parse(CHECK.stem, CHECK.read_text(encoding="utf-8"))
    assert not parsed.problems
    assert {bound.name for bound in parsed.bounds} == set(WAITING)
    assert parsed.case == "replaced"
