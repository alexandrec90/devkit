"""checks/dashboard_failures_recover.py: whether a dashboard that failed was left that way."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import acceptance as ac
import pytest
from support import load_script

measure = load_script("checks/dashboard_failures_recover.py")

CHECK = Path(__file__).resolve().parents[1] / ac.CHECKS_DIR / "dashboard-failures-recover.toml"
DOCKER = "could not wake: Docker is not answering on this PC; see x.log"
# As the gateway of 2026-12-25 worded it, which the check has to read as the same failure.
OLD_DOCKER = "could not wake: exited (1) before serving: [album] failed with 1: docker compose up"
BROKEN = "could not wake: exited (1) before serving: Error: broken; see x.log"
REPORTED = "failing for 30 min; on the ledger for a fixer"


@pytest.fixture
def run(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("DEVKIT_ACCEPTANCE_SINCE", raising=False)

    def measured(*rows, docker=True):
        now = dt.datetime.now().astimezone()
        lines = [
            f"{(now - dt.timedelta(minutes=ago)).isoformat(timespec='seconds')} {said}"
            for ago, said in rows
        ]
        (tmp_path / "logs").mkdir(exist_ok=True)
        (tmp_path / "logs" / "dashboards.log").write_text("\n".join(lines), encoding="utf-8")
        monkeypatch.setattr(measure, "docker_answers", lambda: docker)
        assert measure.main(["x", str(tmp_path)]) == 0
        said = dict(line.split(" = ") for line in capsys.readouterr().out.splitlines())
        return tuple(int(value) for value in said.values())

    return measured


@pytest.mark.parametrize("said", [DOCKER, OLD_DOCKER])
def test_the_owners_case_is_red(run, said):
    assert run((72, f"photolab: {said}")) == (1, 0, 1)
    assert run((72, f"photolab: {said}"), docker=False) == (1, 0, 0)


def test_one_that_started_since_is_not_left(run):
    rows = [(200, f"photolab: {DOCKER}"), (180, "photolab: awake on 5000 after 9.1s")]
    assert run(*rows) == (1, 0, 0)


def test_one_that_keeps_failing_must_reach_a_fixer(run):
    rows = [(200, f"radio: {BROKEN}"), (10, f"radio: {BROKEN}")]
    assert run(*rows) == (2, 1, 0)
    assert run(*rows, (10, f"radio: {REPORTED}")) == (2, 0, 0)


def test_another_pcs_dashboard_and_other_lines_are_not_counted(run):
    rows = [
        (300, "gateway 42 starting"),
        (300, "radio: runs on pc-b; forwarded over ssh"),
        (200, f"radio: {BROKEN}"),
    ]
    assert run(*rows) == (0, 0, 0)


def test_it_counts_from_the_install(run, monkeypatch):
    since = dt.datetime.now() - dt.timedelta(minutes=60)
    monkeypatch.setenv("DEVKIT_ACCEPTANCE_SINCE", since.isoformat())
    assert run((200, f"radio: {BROKEN}")) == (0, 0, 0)


def test_no_log_is_an_error(tmp_path):
    assert measure.main(["x", str(tmp_path)]) == 1


def test_the_check_bounds_what_the_measure_prints():
    check = ac.parse(CHECK.stem, CHECK.read_text(encoding="utf-8"))
    names = {"failed_starts", "left_failed", "left_failed_with_docker_up"}
    assert {bound.name for bound in check.bounds} == names
