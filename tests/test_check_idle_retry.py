"""checks/idle_retry_lands.py: the measure robo QA failed devkit #1340's WSL promise against."""

from __future__ import annotations

import datetime as dt
import os
import subprocess
from types import SimpleNamespace

import pytest
from support import REPO_ROOT, load_script

lands = load_script("checks/idle_retry_lands.py")
worker = load_script("scripts/elevated_worker.py")
apps = load_script("scripts/machine-apps.py")
acceptance = load_script("scripts/acceptance.py")

# desktop-ml5f3pj's own artifact, newest first.
LOG = (
    "=== 2026-12-25 15:05\n"
    "  stopped Docker Desktop for its upgrade\n"
    "  a machine app is behind; inside its rate limit; request dropped\n"
    "  started Docker Desktop again\n"
    "=== 2026-12-25 14:15\n"
    "  held Docker and WSL for another night: someone is using this PC\n"
    "  a machine app is behind; inside its rate limit; request dropped\n"
    "=== 2026-12-19 01:23\n"
    "  stopped Docker Desktop for its upgrade\n"
    "  upgraded Docker.DockerDesktop 4.98.0 -> 4.103.0\n"
)


def record(version: str) -> str:
    return f"\r\n{worker.WSL_KEY}\r\n    Version    REG_SZ    {version}\r\n\r\n"


def test_only_a_run_that_stopped_docker_and_was_refused_counts():
    refused = lambda log, since: lands.stops_refused(lands.runs_from(log, since))
    assert refused(LOG, None) == 1
    assert refused(LOG, dt.datetime(2026, 12, 25, 15, 5)) == 1
    assert refused(LOG, dt.datetime(2026, 12, 25, 15, 6)) == 0
    assert refused("", None) == 0


STOP = f"  {lands.STOPPED}\n"


@pytest.mark.parametrize(
    ("body", "chance"),
    [
        (f"{STOP}  upgraded Microsoft.WSL 2.6.3.0 -> 3.0.5.0\n", True),
        (f"{STOP}  held Microsoft.WSL: Docker is running\n", True),
        (f"{STOP}  FAILED (wsl --update exited 1) Microsoft.WSL 2.6.3.0\n", True),
        (f"{STOP}  a machine app is behind; inside its rate limit; request dropped\n", True),
        ("  Docker Desktop would not stop, so it and WSL wait for another night\n", True),
        (f"  {apps.HELD_FOR}Docker does not answer\n", True),
        (f"  {apps.CURRENT}\n", True),
        (f"  {apps.HELD_FOR_USE}\n  held Microsoft.WSL: Docker is running\n", False),
        ("  offline: winget's listing: no answer\n", False),
        ("  dry run -- pass --yes to upgrade\n", False),
    ],
)
def test_a_pass_is_the_case_whatever_came_of_it_unless_it_had_no_chance(body, chance):
    assert lands.could_update(body) is chance


@pytest.mark.parametrize("name", ["owed-run-lands-wsl", "idle-retry-updates-wsl"])
@pytest.mark.parametrize(
    ("body", "version", "passed", "waiting"),
    [
        (f"  {apps.HELD_FOR_USE}\n", "2.6.3.0", False, True),
        (f"{STOP}  held Microsoft.WSL: Docker is running\n", "2.6.3.0", False, False),
        (f"{STOP}  upgraded Microsoft.WSL 2.6.3.0 -> 3.0.5.0\n", "3.0.5.0", True, False),
    ],
)
def test_the_checks_wait_for_an_idle_pass_and_fail_one_that_left_wsl(
    name, body, version, passed, waiting, tmp_path, monkeypatch, capsys
):
    """A pass that stopped Docker and left WSL at 2.6.3 read as waiting for two weeks."""
    monkeypatch.setattr(
        lands.subprocess, "run", lambda *a, **_k: subprocess.CompletedProcess(a, 0, record(version))
    )
    monkeypatch.delenv("DEVKIT_ACCEPTANCE_SINCE", raising=False)
    monkeypatch.setattr(lands, "WORKER", tmp_path / "none.py")
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "machine-apps.log").write_text(
        f"=== 2026-12-27 15:05\n{body}", encoding="utf-8"
    )
    assert lands.main(["x", str(tmp_path)]) == 0
    text = (REPO_ROOT / "checks" / f"{name}.toml").read_text(encoding="utf-8")
    check = acceptance.parse(name, text)
    assert not check.problems
    result = acceptance.judge(check, acceptance.readings(capsys.readouterr().out))
    assert (result.passed, result.waiting) == (passed, waiting)


@pytest.mark.parametrize(
    ("version", "moved"), [("2.6.3.0", 0), ("2.6.4.0", 1), ("3.0.5.0", 1), ("x", None)]
)
def test_wsl_moved_is_read_off_its_own_record(version, moved):
    assert lands.moved(record(version)) == moved


def test_a_moment_with_an_offset_is_compared_as_local_time():
    aware = dt.datetime(2026, 12, 25, 15, 5, tzinfo=dt.UTC)
    assert lands.local_time(aware.isoformat()) == aware.astimezone().replace(tzinfo=None)
    assert lands.local_time("2026-12-25T15:05:00") == dt.datetime(2026, 12, 25, 15, 5)
    assert lands.local_time("") is None


def test_the_count_starts_at_the_later_of_the_install_and_the_workers(tmp_path):
    """A retry between the merge and the worker's reinstall met the old worker."""
    copy = tmp_path / "elevated_worker.py"
    assert lands.counted_from("", copy) is None
    assert lands.counted_from("2026-12-25T15:05:00", copy) == dt.datetime(2026, 12, 25, 15, 5)
    copy.write_text("", encoding="utf-8")
    installed = dt.datetime(2026, 12, 26, 11, 41)
    os.utime(copy, (installed.timestamp(), installed.timestamp()))
    assert lands.counted_from("2026-12-25T15:05:00", copy) == installed + lands.WINDOW
    assert lands.counted_from("2026-12-28T00:00:00", copy) == dt.datetime(2026, 12, 28)
    assert lands.WINDOW.total_seconds() == worker.APPS_EVERY
    assert str(lands.WORKER) == rf"{worker.HOME}\elevated_worker.py"


def test_the_check_over_ssh_sends_its_own_copy_of_the_script():
    """The other PC's checkout may be a merge behind, and its copy then prints other names."""
    text = (REPO_ROOT / "checks/owed-run-lands-wsl.toml").read_text(encoding="utf-8")
    (command,) = acceptance.parse("owed-run-lands-wsl", text).run
    assert command.endswith('< "{checkout}/checks/idle_retry_lands.py"')
    assert command.count("idle_retry_lands.py") == 1


def test_it_reads_the_record_and_the_words_the_scripts_write():
    assert lands.WSL_RECORD == worker.WSL_INSTALLED
    passes = (REPO_ROOT / "scripts/machine-apps.py").read_text(encoding="utf-8")
    assert lands.STOPPED in passes
    in_use, offline, dry_run = lands.NO_CHANCE
    assert in_use == apps.HELD_FOR_USE
    assert dry_run in passes
    machine = SimpleNamespace(
        run=lambda *_a: subprocess.CompletedProcess([], 1, "", "no"), online=lambda: False
    )
    said = apps.Report()
    assert apps.read_listing("winget", said, machine) == ""
    assert offline in said.lines[0]
    assert lands.DROPPED in (REPO_ROOT / "scripts/elevated_worker.py").read_text(encoding="utf-8")
    assert lands.RUN.pattern.startswith(f"^{apps.RUN_MARKER}")


def test_main_prints_every_reading_or_says_what_it_could_not_read(tmp_path, monkeypatch, capsys):
    said = [record("2.6.3.0")]
    monkeypatch.setattr(
        lands.subprocess, "run", lambda *a, **_k: subprocess.CompletedProcess(a, 0, said[0], "")
    )
    monkeypatch.delenv("DEVKIT_ACCEPTANCE_SINCE", raising=False)
    monkeypatch.setattr(lands, "WORKER", tmp_path / "none.py")
    assert lands.main(["x", str(tmp_path)]) == 1
    assert "cannot read" in capsys.readouterr().out
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "machine-apps.log").write_text(LOG, encoding="utf-8")
    assert lands.main(["x", str(tmp_path)]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "idle_passes = 2",
        "wsl_left_behind = 1",
        "wsl_moved = 0",
        "stops_refused = 1",
    ]
    said[0] = ""
    assert lands.main(["x", str(tmp_path)]) == 1
    assert "could not be read" in capsys.readouterr().out
