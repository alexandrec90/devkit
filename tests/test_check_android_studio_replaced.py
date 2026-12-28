"""checks/android_studio_replaced.py: whether the worker replaced Android Studio, and what it
must not call a success, a wait or a failure."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import acceptance as ac
import pytest
from support import load_script

check = load_script("checks/android_studio_replaced.py")

CHECK = Path(__file__).resolve().parents[1] / ac.CHECKS_DIR / "android-studio-replaced.toml"
VERB = "upgrade-machine-apps:"
MOVED = "Google.AndroidStudio 2025.2 -> 2026.2.3.7"
REFUSED = f"2026-12-27T17:36:46Z {VERB} FAILED (exit 0x8a150114) {MOVED}"
# What the worker whose uninstaller hung left on 2026-12-28, 80 minutes before its fixed code
# moved the app.
OLD_WORKER = (
    f"2026-12-28T16:10:08Z {VERB} FAILED (exit 0x0 taking the old one off, still there) {MOVED}"
)
UPGRADED = f"2026-12-29T10:05:11Z {VERB} upgraded {MOVED}"
LEFT_OFF = (
    f"2026-12-29T10:05:11Z {VERB} FAILED (exit 0x1, the old one is off: install "
    f"Google.AndroidStudio again) {MOVED}"
)
STILL_THERE = (
    f"2026-12-29T10:05:11Z {VERB} FAILED (exit 0x1 taking the old one off, still there) {MOVED}"
)
IN_USE = f"2026-12-29T10:05:11Z {VERB} held {MOVED}: studio64.exe is running"
TOO_LATE = f"2026-12-29T10:05:11Z {VERB} held {MOVED}: too late in this run to take it off"
UNNAMED = f"2026-12-30T10:05:11Z {VERB} upgraded Microsoft.Edge 159.0 -> 160.0"
DROPPED = f"2026-12-30T11:05:11Z {VERB} behind; inside its rate limit; request dropped"
NEXT = "2026.3.1.4"
NEXT_MOVED = f"Google.AndroidStudio 2026.2.3.7 -> {NEXT}"
NEXT_FAILED = STILL_THERE.replace(MOVED, NEXT_MOVED)
NEXT_TOO_LATE = TOO_LATE.replace(MOVED, NEXT_MOVED)
NEXT_UPGRADED = UPGRADED.replace(MOVED, NEXT_MOVED)
AFTER_LAST_RUN = dt.datetime(2026, 12, 29, 6, tzinfo=dt.UTC)
FILES = check.BASELINE
WAITING = dict.fromkeys(check.READINGS, 0)


def answer(
    *log: str,
    installed: str = "2025.2",
    files: str = FILES,
    task: str = "Ready",
    started: str = "2026-12-28T16:05:00Z",
    offered: str = "",
) -> str:
    # winget's own table, which has no last column where it has nothing newer.
    row = f"Android Studio Google.AndroidStudio {installed.split()[0] if installed else ''}"
    said = {
        "task": task,
        "started": json.dumps({"upgrade-machine-apps": check.moment(started).timestamp()}),
        "log": "\r\n".join(log),
        "installed": installed,
        "offered": f"Name           Id                   Version\r\n{'-' * 46}\r\n{row} {offered}",
        "files": files,
        "end": "",
    }
    return "".join(f"== {name}\r\n{text}\r\n" for name, text in said.items())


@pytest.fixture
def record(tmp_path):
    return check.load(tmp_path / "none.json")


def read(said, record, now=AFTER_LAST_RUN):
    return check.measure(said, record, now)[1]


@pytest.mark.parametrize(
    ("said", "changed"),
    [
        (answer(OLD_WORKER), {}),
        (answer(OLD_WORKER, IN_USE), {}),
        (answer(OLD_WORKER, UPGRADED, installed="2026.2"), {"replaced": 1}),
        (answer(OLD_WORKER, UPGRADED, installed="2026.2.3.7"), {"replaced": 1}),
        # Logged as done, and the old one is what Windows still has, alone or beside the new.
        (answer(OLD_WORKER, UPGRADED), {"failed": 1}),
        (answer(OLD_WORKER, UPGRADED, installed="2026.2\r\n2025.2"), {"failed": 1}),
        (answer(OLD_WORKER, UPGRADED, installed=""), {"failed": 1, "gone": 1}),
        (answer(OLD_WORKER, LEFT_OFF, installed=""), {"failed": 1, "gone": 1}),
        (answer(OLD_WORKER, STILL_THERE), {"failed": 1}),
        # A later run put it right.
        (
            answer(LEFT_OFF, UPGRADED.replace("12-29", "12-30"), installed="2026.2"),
            {"replaced": 1},
        ),
        # The fixed code moved it, and logged nothing. The failure before that is history, and
        # the worker itself has yet to be seen to replace one: that waits for the next release.
        (answer(REFUSED, OLD_WORKER, installed="2026.2.3.7"), {}),
        (answer(OLD_WORKER, NEXT_UPGRADED, installed=NEXT), {"replaced": 1}),
        (answer(OLD_WORKER, NEXT_FAILED, installed="2026.2.3.7", offered=NEXT), {"failed": 1}),
        # A release newer than the one first waited for is one to replace too, from the run
        # that first named it.
        (
            answer(NEXT_TOO_LATE, UNNAMED, installed="2026.2.3.7", offered=NEXT),
            {"passed_over": 2},
        ),
        # Between the two steps nothing is logged yet; a run cut short there never logs.
        (answer(OLD_WORKER, installed="", task="Running"), {}),
        (answer(OLD_WORKER, installed="", started="2026-12-29T05:40:00Z"), {"gone": 1}),
        # Runs that left it there with nobody using it. A dropped request is not a run.
        (answer(OLD_WORKER, TOO_LATE), {"passed_over": 1}),
        (answer(OLD_WORKER, TOO_LATE, UNNAMED, DROPPED), {"passed_over": 2}),
        (answer(OLD_WORKER, IN_USE, UNNAMED), {"passed_over": 1}),
        # The new version is not one to replace.
        (answer(OLD_WORKER, UPGRADED, UNNAMED, installed="2026.2"), {"replaced": 1}),
    ],
)
def test_what_each_outcome_reads_as(said, changed, record):
    assert read(said, record) == {**WAITING, **changed}


def test_a_replacement_the_worker_did_not_log_waits_for_its_next_one(record):
    """The worker's failure stays its newest word, about code that is no longer there."""
    assert read(answer(OLD_WORKER, installed="2026.2.3.7"), record) == WAITING
    parsed = ac.parse(CHECK.stem, CHECK.read_text(encoding="utf-8"))
    assert parsed.case_days == ac.MAX_CASE_DAYS


def test_the_release_after_it_is_one_to_replace_from_when_winget_offers_it(record):
    here = {"installed": "2026.2.3.7", "offered": NEXT}
    before = check.moment("2026-12-30T12:00:00Z")
    # The run of that morning had nothing to take up.
    assert read(answer(UNNAMED, installed="2026.2.3.7"), record, before) == WAITING
    assert read(answer(UNNAMED, **here), record, before) == WAITING
    missed = [UNNAMED.replace("12-30", day) for day in ("12-31", "12-30")]
    after = check.moment("2026-12-31T12:00:00Z")
    assert read(answer(*missed, **here), record, after)["passed_over"] == 1
    # One reading in which winget says nothing forgets none of that.
    silent = answer(*missed, **here).replace(check.APP, "")
    assert read(silent, record, after)["passed_over"] == 1
    overdue = check.moment("2026-12-31T10:05:11Z") + check.RUN_DUE
    read(answer(*missed, **here), record, overdue)
    late = overdue + dt.timedelta(hours=1)
    assert read(answer(*missed, **here), record, late)["hours_unrun"] == 1

    done = f"2027-01-02T10:05:11Z {VERB} upgraded {check.APP} 2026.2.3.7 -> {NEXT}"
    said = answer(*missed, done, installed=NEXT)
    assert read(said, record, late) == {**WAITING, "replaced": 1}
    assert "offered_since" not in record


def test_the_log_says_what_is_newer_where_winget_does_not_answer(record):
    named = NEXT_TOO_LATE.replace("12-29", "12-31")
    # The run of the day before had nothing to take up.
    said = answer(UNNAMED, named, installed="2026.2.3.7")
    assert read(said.replace(f"Studio {check.APP}", "Studio"), record)["passed_over"] == 1
    # Winget's own word that there is nothing newer, a release withdrawn say, outranks it.
    assert read(said, record) == WAITING


def edited(old: str, new: str) -> str:
    assert old in FILES
    return FILES.replace(old, new)


SETTINGS = next(line for line in FILES.splitlines() if "Roaming" in line)
NEW_SETTINGS = SETTINGS.replace("2026-01-31", "2026-12-28").replace("2025.2.3", "2026.2.3")


@pytest.mark.parametrize(
    ("files", "missing"),
    [
        (FILES, 0),
        # The new version's own folder beside the old one is no loss; in its place it is.
        (FILES + NEW_SETTINGS, 0),
        (edited(SETTINGS, NEW_SETTINGS), 1),
        # One SDK package gone, emptied, or made again by the setup wizard.
        ("\n".join(line for line in FILES.splitlines() if "platforms" not in line), 1),
        (edited("|11343|", "|12|"), 1),
        (edited("2026-01-31T02:15:36", "2026-12-28T10:15:36"), 1),
        # adb made both its keys again.
        (edited("2026-03-19T00:01:25", "2026-12-28T10:15:36"), 2),
        # A whole kind gone counts itself too.
        ("\n".join(line for line in FILES.splitlines() if ".android|" not in line), 5),
    ],
)
def test_the_owners_files_are_held_to_what_was_there_before(files, missing, record):
    said = answer(OLD_WORKER, UPGRADED, installed="2026.2", files=files)
    for _again in range(2):  # a loss is not forgotten at the next reading
        assert read(said, record) == {**WAITING, "replaced": 1, "owner_files_missing": missing}


def test_what_the_owner_changes_is_no_loss(record):
    fewer = edited("|11343|", "|12|")
    assert read(answer(OLD_WORKER, files=fewer), record) == WAITING
    done = answer(OLD_WORKER, UPGRADED, installed="2026.2", files=fewer)
    assert read(done, record)["owner_files_missing"] == 0
    # Nor after the replacement, once it is known to have lost nothing.
    later = done.replace("|170|", "|3|")
    assert read(later, record)["owner_files_missing"] == 0


@pytest.mark.parametrize(
    "unsettled", [{"task": "Running"}, {"started": "2026-12-29T05:40:00Z"}], ids=["now", "cut"]
)
def test_what_a_run_is_doing_never_becomes_the_before(unsettled, record):
    fewer = edited("|11343|", "|12|")
    read(answer(OLD_WORKER, files=fewer, **unsettled), record)
    done = answer(OLD_WORKER, UPGRADED, installed="2026.2", files=fewer)
    assert read(done, record)["owner_files_missing"] == 1


def test_hours_on_without_a_run_are_counted_only_once_one_is_overdue(record):
    def after(hours):
        now = check.moment("2026-12-28T16:10:08Z") + check.RUN_DUE + dt.timedelta(hours=hours)
        return read(answer(OLD_WORKER), record, now)["hours_unrun"]

    # The gap in which the PC may have been off counts for an hour at most.
    assert [after(at) for at in (-0.5, 0.5, 1, 9)] == [0, 0.5, 1, 2]
    assert read(answer(OLD_WORKER, UNNAMED), record)["hours_unrun"] == 0


def test_a_pc_that_is_off_keeps_its_readings_and_one_that_cannot_be_read_fails(
    monkeypatch, capsys, tmp_path
):
    path = tmp_path / "logs" / "record.json"

    def off(*_args):
        raise check.Off("Connection timed out")

    def said():
        code = check.main(["pc", str(path)], AFTER_LAST_RUN)
        return code, capsys.readouterr().out

    monkeypatch.setattr(check, "ask", off)
    code, out = said()
    assert code == 0
    assert "pc is off" in out
    assert ac.readings(out) == WAITING

    gone = {**WAITING, "gone": 1}
    monkeypatch.setattr(check, "ask", lambda *_args: answer(OLD_WORKER, installed=""))
    assert ac.readings(said()[1]) == gone
    monkeypatch.setattr(check, "ask", off)
    assert ac.readings(said()[1]) == gone

    monkeypatch.setattr(check, "ask", lambda *_args: "== log\n")
    code, out = said()
    assert code == 1
    assert "could not be read" in out


def test_a_broken_record_starts_from_the_reading_taken_by_hand(tmp_path):
    path = tmp_path / "record.json"
    path.write_text("{", encoding="utf-8")
    kept = check.load(path)
    assert {kind for kind, _created, _files in kept["before"].values()} == set(check.KINDS)
    check.save(path, kept)
    assert check.load(path) == kept


def test_the_check_bounds_every_reading_and_waits_only_for_the_replacement():
    parsed = ac.parse(CHECK.stem, CHECK.read_text(encoding="utf-8"))
    assert not parsed.problems
    assert {bound.name for bound in parsed.bounds} == set(check.READINGS)
    assert parsed.case == "replaced"
