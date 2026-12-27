"""checks/apps_stay_current.py: what is behind on every PC, and for how many nights.

Its first version read one PC's own job log, so it passed whatever the other PCs, or an app
the job never named, had pending (2026-12-27).
"""

from __future__ import annotations

import datetime as _dt
import json
import subprocess
from pathlib import Path

import acceptance as ac
import pytest
from support import load_script

check = load_script("checks/apps_stay_current.py")

CHECK = Path(__file__).resolve().parents[1] / ac.CHECKS_DIR / "apps-stay-current.toml"
NOON = _dt.datetime(2026, 12, 27, 12, 0)
NOTHING = "No installed package found matching input criteria.\n"
ZOOM = ("Zoom Workplace", "Zoom.Zoom.EXE", "7.1.9 (48550)", "7.3.0 (55624)")
BATTLE = ("Battle.net", "Blizzard.BattleNet", "Unknown", "2.0.0.4232")
CONFIG = """Host elsewhere
# >>> devkit fleet
Host pc-one
  User me
Host PC-TWO
# <<< devkit fleet
Host github.com
"""


def table(*apps: tuple[str, str, str, str]) -> str:
    if not apps:
        return NOTHING
    lines = [("Name", "Id", "Version", "Available"), *apps]
    drawn = [f"{a:<18}{b:<44}{c:<26}{d}" for a, b, c, d in lines]
    return "\n".join([drawn[0], "-" * 100, *drawn[1:], f"{len(apps)} upgrades available."]) + "\n"


def answer(listing: str = NOTHING, **changed: str) -> str:
    said = {
        "all": listing,
        "machine": NOTHING,
        "user": listing,
        "installed": "41",
        "wsl": "3.0.5.0",
        "wsl newest": "Version: 3.0.5",
        "unversioned": "",
        "uv": "uv 0.14.0 (9f9286029 2026-12-01)",
        "uv newest": "Version: 0.14.0",
        "pythons": "[]",
        "docker": "4.103.0",
        "docker newest": "Version: 4.103.0",
        "up": "99999",
        **{name.replace("_", " "): text for name, text in changed.items()},
        "end": "",
    }
    return "".join(f"== {name}\r\n{text}\n" for name, text in said.items())


def python(version: str, path: str | None = None, **more: str) -> dict[str, str | None]:
    return {"version": version, "path": path, "implementation": "cpython", **more}


# --- what one PC says -------------------------------------------------------------


def test_an_app_any_listing_names_is_behind_whatever_its_version_looks_like():
    machine = table(("7-Zip", "7zip.7zip", "24.09", "26.00"))
    assert check.read(answer(table(ZOOM), machine=machine)).behind == {
        "Zoom.Zoom.EXE": ("7.1.9 (48550)", "7.3.0 (55624)"),
        "7zip.7zip": ("24.09", "26.00"),
    }


def test_a_current_pc_has_nothing_behind():
    reading = check.read(answer())
    assert (reading.behind, reading.notes) == ({}, [])


def test_wsl_and_uv_are_behind_winget_newest_though_no_listing_says_so():
    said = answer(wsl="2.6.3.0", uv="uv 0.11.29 (abc 2026-07-01)")
    assert check.read(said).behind == {
        "Microsoft.WSL": ("2.6.3", "3.0.5"),
        "astral-sh.uv": ("0.11.29", "0.14"),
    }


def test_a_pc_without_wsl_uv_or_docker_owes_none():
    reading = check.read(answer(wsl="", uv="", pythons="", docker=""))
    assert (reading.behind, reading.docker) == ({}, "")


def test_docker_is_read_by_itself_though_no_listing_names_it():
    reading = check.read(answer(docker="4.98.0"))
    assert reading.behind == {check.DOCKER: ("4.98", "4.103")}
    assert reading.docker == "Docker is 4.98, winget's newest 4.103"
    # One spelling whether the listing names it or not, or its nights would start over.
    listed = table(("Docker Desktop", check.DOCKER, "4.98.0", "4.103.0"))
    assert check.read(answer(listed, docker="4.98.0")).behind == reading.behind


def test_a_uv_python_is_behind_only_a_newer_final_patch_of_its_own_minor():
    listed = [
        python("3.14.7"),
        python("3.14.2", "C:/a"),
        python("3.13.9", "C:/b"),
        python("3.12.1"),
        python("3.15.0a3"),
        python("3.14.9", implementation="pypy"),
    ]
    assert check.read(answer(pythons=json.dumps(listed))).behind == {
        "Python 3.14 (default)": ("3.14.2", "3.14.7")
    }


@pytest.mark.parametrize(
    ("program", "counted"),
    [("2.54.2.18141", False), ("1.9.0.0", True), ("2.0.0.4232", True), ("", True)],
)
def test_an_unknown_version_is_excused_only_by_a_newer_program(program, counted):
    said = answer(table(BATTLE), unversioned=f"Battle.net|{program}" if program else "")
    reading = check.read(said)
    assert bool(reading.behind) is counted
    assert len(reading.notes) == (not counted)


@pytest.mark.parametrize(
    ("said", "why"),
    [
        ("== all\n" + NOTHING, "did not finish"),
        (answer("Failed in attempting to update the source\n"), "listing (all)"),
        (answer(table(ZOOM).replace("1 upgrades", "2 upgrades")), "listing (all)"),
        (answer(installed="1"), "no installed apps"),
        (answer(wsl_newest=""), "newest wsl"),
        (answer(uv_newest=""), "newest uv"),
        (answer(docker_newest=""), "newest docker"),
        (answer(up=""), "been up"),
        (answer(pythons="error: no"), "not JSON"),
    ],
)
def test_an_answer_that_is_not_a_full_reading_is_never_nothing_behind(said, why):
    with pytest.raises(check.Unreadable) as raised:
        check.read(said)
    assert why in str(raised.value)


# --- asking a PC ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "error"),
    [
        ("ssh: connect to host 100.1.1.1 port 22: Connection timed out", "Off"),
        ("ssh: Could not resolve hostname pc-one: No such host is known.", "Off"),
        ("me@pc-one: Permission denied (publickey).", "Unreadable"),
    ],
)
def test_a_pc_that_is_off_is_told_from_one_that_refuses(monkeypatch, line, error):
    failed = subprocess.CompletedProcess([], 255, b"", f"** warning\r\n{line}\r\n".encode())
    monkeypatch.setattr(check.subprocess, "run", lambda *_a, **_k: failed)
    with pytest.raises(getattr(check, error), match=line.split(":")[0]):
        check.ask("pc-one", check.PROBE)


def test_a_probe_that_hangs_or_cannot_start_is_unreadable(monkeypatch):
    for error in (subprocess.TimeoutExpired("ssh", 1), FileNotFoundError("ssh")):

        def run(*_a, _error=error, **_k):
            raise _error

        monkeypatch.setattr(check.subprocess, "run", run)
        with pytest.raises(check.Unreadable):
            check.ask("pc-one", check.PROBE)


def test_a_peer_is_asked_over_ssh_and_this_pc_directly(monkeypatch):
    asked = []

    def run(argv, **_k):
        asked.append(argv)
        return subprocess.CompletedProcess(argv, 0, "é".encode(), b"")

    monkeypatch.setattr(check.subprocess, "run", run)
    assert check.ask("pc-one", check.PROBE) == check.ask("", check.PROBE) == "é"
    assert [argv[0] for argv in asked] == ["ssh", "powershell"]
    assert asked[0][-2:] == ["pc-one", " ".join(asked[1])]
    # A login whose shell is cmd.exe is refused a longer line.
    assert len(asked[0][-1]) < 8191


def test_the_fleet_is_the_block_devkit_writes():
    assert check.fleet(CONFIG) == ["pc-one", "PC-TWO"]
    assert check.fleet("Host pc-one\n") == []


# --- the nights -------------------------------------------------------------------


class Fleet:
    """Three PCs, and the runs of the check against them."""

    def __init__(self, tmp_path, monkeypatch, capsys):
        self.said: dict[str, str | Exception] = dict.fromkeys(("", "pc-one", "PC-TWO"), answer())
        self.shown: str | Exception = "Version: 1"
        self.path = tmp_path / "logs" / "record.json"
        self.home, self.capsys = tmp_path, capsys
        (tmp_path / ".ssh").mkdir()
        (tmp_path / ".ssh" / "config").write_text(CONFIG, encoding="utf-8")
        monkeypatch.setattr(check.socket, "gethostname", lambda: "HERE")
        monkeypatch.setattr(check, "ask", self.ask)

    def ask(self, host: str, script: str) -> str:
        said = self.said[host]
        if script != check.PROBE:
            app = next(line for line in script.splitlines() if line.startswith("'== "))
            said = self.shown
            if isinstance(said, str):
                said = f"== {app.split()[1].rstrip(chr(39) + ';')}\n{said}\n== end\n"
        if isinstance(said, Exception):
            raise said
        return said

    def run(self, now: _dt.datetime) -> dict[str, float]:
        assert check.main([str(self.path)], now, self.home) == 0
        self.out = self.capsys.readouterr().out
        lines = [line for line in self.out.splitlines() if " = " in line]
        return {name: float(value) for name, value in (line.split(" = ") for line in lines)}

    def nights(self, count: int, start: _dt.datetime = NOON) -> dict[str, float]:
        for night in range(count + 1):
            said = self.run(start + _dt.timedelta(days=night))
        return said


@pytest.fixture
def pcs(tmp_path, monkeypatch, capsys):
    return Fleet(tmp_path, monkeypatch, capsys)


def test_an_app_left_behind_on_another_pc_is_counted_there_by_the_night(pcs):
    pcs.said["pc-one"] = answer(table(ZOOM))
    assert pcs.run(NOON)["nights_behind"] == 0
    assert pcs.nights(3) == {
        "nights_behind": 3,
        "docker_nights": 0,
        "apps_behind": 1,
        "pcs_measured": 3,
        "pcs_unreadable": 0,
    }
    assert "Zoom.Zoom.EXE 7.1.9 (48550) -> 7.3.0 (55624): 3 night(s)" in pcs.out


def test_a_day_counts_once_and_turns_after_the_nightly_job(pcs):
    pcs.said[""] = answer(table(ZOOM))
    for hours in (0, 6, 11.5, 19.5):
        assert pcs.run(NOON + _dt.timedelta(hours=hours))["nights_behind"] == 0
    assert pcs.run(NOON + _dt.timedelta(hours=21))["nights_behind"] == 1


def test_docker_left_behind_by_one_nightly_run_is_counted_until_it_moves(pcs):
    pcs.said["pc-one"] = answer(docker="4.98.0")
    # Before the run, and while it may still be at work, nothing was missed.
    for hours in (0, 16, 19.5):
        assert pcs.run(NOON + _dt.timedelta(hours=hours))["docker_nights"] == 0
    assert pcs.run(NOON + _dt.timedelta(hours=21))["docker_nights"] == 1
    assert "4.98 -> 4.103: 1 night(s), not moved by the nightly run of ['2026-12-28']" in pcs.out
    # Neither a restart nor a newer release forgives it; an upgrade does.
    pcs.said["pc-one"] = answer(docker="4.98.0", docker_newest="Version: 4.104.0", up="5")
    assert pcs.run(NOON + _dt.timedelta(hours=24))["docker_nights"] == 1
    pcs.said["pc-one"] = answer(docker="4.103.0", docker_newest="Version: 4.104.0")
    assert pcs.run(NOON + _dt.timedelta(hours=25))["docker_nights"] == 0


def test_a_docker_release_out_after_the_nightly_run_missed_none(pcs):
    pcs.said[""] = answer(docker="4.98.0")
    pcs.run(NOON - _dt.timedelta(hours=6))
    assert pcs.run(NOON)["docker_nights"] == 0
    # Every run since counts, read or not.
    assert pcs.run(NOON + _dt.timedelta(days=2))["docker_nights"] == 2


def test_a_pc_off_for_the_nightly_run_owes_docker_like_any_other_app(pcs):
    pcs.said["pc-one"] = answer(docker="4.98.0", up="60")
    said = pcs.nights(3)
    assert (said["docker_nights"], said["nights_behind"]) == (0, 3)


def test_a_newer_release_does_not_restart_the_nights_and_an_update_does(pcs):
    pcs.said[""] = answer(table(ZOOM))
    pcs.nights(2)
    pcs.said[""] = answer(table((*ZOOM[:3], "7.4.0 (1)")))
    assert pcs.run(NOON + _dt.timedelta(days=3))["nights_behind"] == 3
    pcs.said[""] = answer(table((*ZOOM[:2], "7.3.0 (55624)", "7.4.0 (1)")))
    assert pcs.run(NOON + _dt.timedelta(days=4))["nights_behind"] == 0


def test_a_pc_that_is_off_keeps_its_last_reading_and_is_not_measured_until_watched(pcs):
    pcs.said["PC-TWO"] = check.Off("Connection timed out")
    said = pcs.nights(3)
    assert (said["pcs_measured"], said["pcs_unreadable"]) == (2, 0)
    assert "pc-two: last read never, 0 night(s) watched; off: Connection timed out" in pcs.out
    pcs.said["pc-one"] = answer(table(ZOOM))
    pcs.nights(3, NOON + _dt.timedelta(days=4))
    pcs.said["pc-one"] = check.Off("Connection timed out")
    assert pcs.run(NOON + _dt.timedelta(days=9))["nights_behind"] == 3


def test_a_pc_that_answers_and_cannot_be_read_is_counted_after_a_day(pcs):
    pcs.said["pc-one"] = check.Unreadable("Permission denied")
    assert pcs.run(NOON)["pcs_unreadable"] == 0
    assert pcs.run(NOON + _dt.timedelta(hours=25))["pcs_unreadable"] == 1
    pcs.said["pc-one"] = answer()
    assert pcs.run(NOON + _dt.timedelta(hours=26))["pcs_unreadable"] == 0


def test_an_app_winget_has_no_installer_for_there_is_named_and_not_counted(pcs):
    pcs.said["pc-one"] = answer(table(ZOOM))
    pcs.shown = f"Installer:\n  {check.NO_INSTALLER}; see logs for more details."
    assert pcs.nights(3)["nights_behind"] == 0
    assert "not counted: Zoom.Zoom.EXE" in pcs.out
    pcs.shown = check.Unreadable("no answer")
    assert pcs.run(NOON + _dt.timedelta(days=4))["nights_behind"] == 0
    # Its nights were kept, so an installer that turns up owes the update at once.
    pcs.shown = "Installer:\n  Installer Type: exe"
    assert pcs.run(NOON + _dt.timedelta(days=5))["nights_behind"] == 5


def test_a_broken_record_starts_over_and_a_pc_out_of_the_fleet_leaves_it(pcs):
    pcs.path.parent.mkdir()
    pcs.path.write_text("{", encoding="utf-8")
    assert pcs.run(NOON)["pcs_measured"] == 0
    (pcs.home / ".ssh" / "config").unlink()
    pcs.run(NOON)
    assert list(json.loads(pcs.path.read_text(encoding="utf-8"))) == ["here"]


# --- the check itself -------------------------------------------------------------


@pytest.mark.parametrize(
    ("nights", "docker", "measured", "unreadable", "outcome"),
    [
        (2, 0, 4, 0, "passed"),
        (0, 0, 3, 0, "waiting"),
        (3, 0, 1, 0, "failed"),
        (1, 1, 1, 0, "failed"),
        (0, 0, 4, 1, "failed"),
    ],
)
def test_the_check_waits_for_every_pc_and_never_for_an_app_left_behind(
    nights, docker, measured, unreadable, outcome
):
    parsed = ac.parse(CHECK.stem, CHECK.read_text(encoding="utf-8"))
    assert (parsed.problems, parsed.case) == ((), "pcs_measured")
    values = {
        "nights_behind": nights,
        "docker_nights": docker,
        "apps_behind": 9,
        "pcs_measured": measured,
        "pcs_unreadable": unreadable,
    }
    said = ac.judge(parsed, values)
    assert (said.passed, said.waiting) == (outcome == "passed", outcome == "waiting")
