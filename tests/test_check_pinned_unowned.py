"""checks/pinned_unowned_span.py: the measure robo QA deferred devkit #1186 to."""

from __future__ import annotations

from pathlib import Path

import acceptance as ac
from support import load_script

span = load_script("checks/pinned_unowned_span.py")

CHECK = Path(__file__).resolve().parents[1] / ac.CHECKS_DIR / "pinned-check-measured-off-owner.toml"


def test_an_unreached_pc_reads_as_nothing_measured_yet():
    assert span.readings(False, "") == {"reached": 0, "measured": 0, "owner_health_runs": 0}


def test_a_measured_check_and_a_clean_log_read_as_measured():
    log = "acceptance devkit/session-test-runs: waiting for its case\nhealth tvshell: passed\n"
    out = f"measured\n{span.SEPARATOR}\n{log}"
    assert span.readings(True, out) == {"reached": 1, "measured": 1, "owner_health_runs": 0}


def test_the_owners_health_step_on_the_pinned_pc_is_counted():
    out = f"{span.SEPARATOR}\nhealth devkit: passed at 476ce4672\n"
    assert span.readings(True, out) == {"reached": 1, "measured": 0, "owner_health_runs": 1}


def test_the_word_measured_in_the_log_is_not_the_result_file():
    out = f"{span.SEPARATOR}\nmeasured\n"
    assert span.readings(True, out)["measured"] == 0


def test_the_remote_line_asks_for_the_result_before_the_log():
    line = span.remote_command()
    assert line.index("measured.json") < line.index(span.SEPARATOR) < line.index("local-e2e")


def test_the_check_waits_on_the_measurement_and_fails_on_the_owners_step():
    check = ac.parse(CHECK.stem, CHECK.read_text(encoding="utf-8"))
    assert not check.problems and check.case == "measured"
    assert check.on in ("", None)
    clean = "reached = 1\nmeasured = 1\nowner_health_runs = 0\n"
    assert ac.judge(check, ac.readings(clean)).passed
    assert ac.judge(check, ac.readings(clean.replace("measured = 1", "measured = 0"))).waiting
    wrong = ac.judge(check, ac.readings(clean.replace("runs = 0", "runs = 1")))
    assert not wrong.passed and not wrong.waiting
