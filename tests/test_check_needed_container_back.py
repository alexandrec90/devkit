"""checks/needed_container_back.py: the measure of a needed container that came back mid-run."""

from __future__ import annotations

from support import load_script

probe = load_script("checks/needed_container_back.py")

ANSWER = "/ibkr_trader-db-1 2026-12-27T14:20:17.761299348Z\n/photolab-db-1 2026-12-27T14:20:18Z\n"


def test_a_start_is_read_with_its_fraction():
    starts = probe.started(ANSWER)
    assert list(starts) == ["ibkr_trader-db-1", "photolab-db-1"]
    assert round(starts["photolab-db-1"] - starts["ibkr_trader-db-1"], 3) == 0.239


def test_a_reader_that_keeps_the_fraction_misses_and_blames_nothing():
    starts = probe.started(ANSWER)

    def exact(name, began):
        return "started only during the run" if starts[name] > began else ""

    assert probe.judge(starts, exact) == (2, 0, 0)


def test_a_reader_that_drops_the_fraction_misses_a_late_start():
    starts = probe.started(ANSWER)

    def whole_seconds(name, began):
        return "started only during the run" if int(starts[name]) > began else ""

    assert probe.judge(starts, whole_seconds) == (2, 1, 0)


def test_a_reader_that_always_blames_is_counted_and_no_container_is_none_read():
    assert probe.judge(probe.started(ANSWER), lambda _name, _began: "down") == (2, 0, 2)
    assert probe.judge(probe.started(""), lambda _name, _began: "") == (0, 0, 0)


def test_the_report_names_what_the_check_bounds():
    assert probe.report(4, 1, 0).splitlines() == [
        "containers_read = 4",
        "late_starts_missed = 1",
        "early_starts_blamed = 0",
    ]
