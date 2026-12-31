"""Tests for `dashboard_failures.py`: when a failed start is tried again, and its ledger row."""

from __future__ import annotations

import subprocess
import types

import dashboard_failures as df
import fix_backlog
import harness_triage as triage
import pytest


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def failures():
    return df.Failures(Clock())


def fail_for(failures, seconds, **kinds):
    failures.failed(**kinds)
    failures.clock.now += seconds
    failures.failed(**kinds)


def test_nothing_is_due_or_owed_until_it_fails(failures):
    failures.clock.now += df.SLOW_RETRY_SECONDS * 5
    assert not failures.due() and not failures.owes_report() and failures.seconds == 0


def test_a_failure_is_due_after_its_wait_and_not_once_it_serves(failures):
    failures.failed()
    failures.clock.now += df.RETRY_SECONDS - 1
    assert not failures.due()
    failures.clock.now += 1
    assert failures.due()
    failures.clear()
    assert not failures.due()


@pytest.mark.parametrize(
    ("engine", "wait"), [(False, df.SLOW_RETRY_SECONDS), (True, df.RETRY_SECONDS)]
)
def test_a_lasting_failure_is_tried_less_often_unless_docker_is_the_cause(failures, engine, wait):
    fail_for(failures, df.LASTS_SECONDS, engine=engine)
    failures.clock.now += wait - 1
    assert not failures.due()
    failures.clock.now += 1
    assert failures.due()


def test_a_lasting_failure_is_reported_hourly_at_most(failures):
    fail_for(failures, df.LASTS_SECONDS - 1)
    assert not failures.owes_report()
    failures.clock.now += 1
    failures.failed()
    assert failures.owes_report() and not failures.owes_report()
    failures.clock.now += df.SLOW_RETRY_SECONDS
    failures.failed()
    assert failures.owes_report()


@pytest.mark.parametrize(
    ("code", "out", "answers"), [(0, "29.10.2\n", True), (0, "", False), (1, "", False)]
)
def test_the_engine_answers_only_with_a_server_version(monkeypatch, code, out, answers):
    done = subprocess.CompletedProcess([], code, out, "")
    monkeypatch.setattr(df.sweep, "run_bounded", lambda _argv, _timeout: done)
    assert df.engine_answers() is answers


def test_a_pc_without_docker_has_no_engine(monkeypatch):
    def missing(_argv, _timeout):
        raise FileNotFoundError("docker")

    monkeypatch.setattr(df.sweep, "run_bounded", missing)
    assert not df.engine_answers()


class Down(RuntimeError):
    pass


def recovery(tmp_path, engine):
    clock = Clock()

    def pause(seconds):
        clock.now += seconds

    machinery = types.SimpleNamespace(
        engine=engine, report=lambda *_a, **_k: None, clock=clock, pause=pause
    )
    return df.Recovery("radio", tmp_path / "radio.log", lambda _line: None, machinery)


def test_a_patient_start_gives_up_when_docker_never_answers(tmp_path):
    one = recovery(tmp_path, engine=lambda: False)
    tries = []

    def start():
        tries.append(one.waiting)
        raise Down

    with pytest.raises(Down):
        one.patiently(start, Down)
    assert tries == ["", ""] and one.waiting == ""
    assert one.clock.now == 1000 + df.ENGINE_WAIT


def test_a_patient_start_waits_for_nothing_but_docker(tmp_path):
    one = recovery(tmp_path, engine=lambda: pytest.fail("not asked"))

    def start():
        raise ValueError

    with pytest.raises(ValueError):
        one.patiently(start, Down)


def test_docker_down_is_read_off_what_a_start_printed():
    assert df.engine_down("Cannot connect to the Docker daemon at unix:///var/run/docker.sock")
    assert not df.engine_down("Error: port 5439 is already allocated")


def test_the_detail_reads_the_same_whatever_the_error_said():
    first = df.finding("radio", "exited (1)", engine=False)
    second = df.finding("radio", "exited (2)", engine=False)
    assert first.headline == second.headline and first.command != second.command


def test_a_report_is_one_row_that_sends_a_fixer_and_keeps_the_output(tmp_path):
    output = tmp_path / "radio.log"
    output.write_text("Error: broken\n", encoding="utf-8")
    df.report(tmp_path, "radio", "exited (1)", output, engine=False)
    output.write_text("Error: broken again\n", encoding="utf-8")
    df.report(tmp_path, "radio", "exited (2)", output, engine=False)
    (row,) = triage.open_items(triage.load(tmp_path), (df.fix_findings.FINDING,))
    assert row.project == "radio" and fix_backlog.sends(row)
    kept = df.Path(row.fields["evidence"])
    assert kept != output and kept.read_text(encoding="utf-8") == "Error: broken\n"


def test_docker_down_is_one_row_whichever_dashboards_it_stops(tmp_path):
    for project in ("radio", "photolab"):
        df.report(tmp_path, project, "Docker", tmp_path / "none.log", engine=True)
    (row,) = triage.open_items(triage.load(tmp_path), (df.fix_findings.FINDING,))
    assert row.project == "devkit" and fix_backlog.sends(row)
