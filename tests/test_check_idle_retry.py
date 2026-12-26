"""checks/idle_retry_lands.py: the measure robo QA failed devkit #1340's WSL promise against."""

from __future__ import annotations

import datetime as dt
import os
import subprocess

import pytest
from support import REPO_ROOT, load_script

lands = load_script("checks/idle_retry_lands.py")
worker = load_script("scripts/elevated_worker.py")
apps = load_script("scripts/machine-apps.py")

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
    assert lands.stops_refused(LOG, None) == 1
    assert lands.stops_refused(LOG, dt.datetime(2026, 12, 25, 15, 5)) == 1
    assert lands.stops_refused(LOG, dt.datetime(2026, 12, 25, 15, 6)) == 0
    assert lands.stops_refused("", None) == 0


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


def test_it_reads_the_record_and_the_words_the_scripts_write():
    assert lands.WSL_RECORD == worker.WSL_INSTALLED
    assert lands.STOPPED in (REPO_ROOT / "scripts/machine-apps.py").read_text(encoding="utf-8")
    assert lands.DROPPED in (REPO_ROOT / "scripts/elevated_worker.py").read_text(encoding="utf-8")
    assert lands.RUN.pattern.startswith(f"^{apps.RUN_MARKER}")


def test_main_prints_both_readings_or_says_what_it_could_not_read(tmp_path, monkeypatch, capsys):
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
    assert capsys.readouterr().out.splitlines() == ["wsl_moved = 0", "stops_refused = 1"]
    said[0] = ""
    assert lands.main(["x", str(tmp_path)]) == 1
    assert "could not be read" in capsys.readouterr().out
