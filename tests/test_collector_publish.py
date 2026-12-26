"""Tests for the push of a collector's data to where the other machines read it."""

from __future__ import annotations

import json

import pytest
from support import load_script

publish = load_script("scripts/collector_publish.py")
config = publish.config

SPORTS = config.Collector(
    "sports_betting", "collector", publish=("no-such-uv", "publish"), publish_minutes=360
)
NOW = 1_000_000.0


class Report:
    def __init__(self):
        self.said, self.failed = [], []

    def say(self, line):
        self.said.append(line)

    def fail(self, line):
        self.failed.append(line)


@pytest.fixture
def push(tmp_path):
    """One pass at `clock` whose push answers `answer`: its report and what it spawned."""

    def run(clock, answer=(0, "Built data-lake\nhandoff: published 3 new\n"), collector=SPORTS):
        report, calls = Report(), []

        def spawn(argv, cwd, timeout, env=None):
            calls.append((tuple(argv), cwd, timeout))
            return answer

        running = [(collector, tmp_path / collector.project)]
        said_to: publish.Reporter = report
        publish.publish(running, tmp_path / publish.RECORD, said_to, lambda: clock, spawn)
        return report, calls

    return run


def test_a_first_push_runs_from_the_checkout_and_says_its_last_line(push, tmp_path):
    report, calls = push(NOW)
    assert calls == [(SPORTS.publish, tmp_path / "sports_betting", publish.TIMEOUT)]
    assert report.said == ["sports_betting: published -- handoff: published 3 new"]
    assert publish.load(tmp_path / publish.RECORD)["sports_betting"][publish.AT] == NOW


def test_a_push_waits_for_its_interval(push):
    push(NOW)
    assert push(NOW + 360 * 60 - 1)[1] == []
    assert len(push(NOW + 360 * 60)[1]) == 1


def test_a_success_stamped_in_the_future_does_not_silence_the_push(push):
    push(NOW)
    assert len(push(NOW - 60)[1]) == 1


def test_a_collector_with_no_push_spawns_nothing_and_writes_nothing(push, tmp_path):
    report, calls = push(NOW, collector=config.Collector("ibkr_trader", "app"))
    assert calls == [] and report.said == []
    assert not (tmp_path / publish.RECORD).exists()


def test_a_failed_push_is_retried_and_fails_the_pass_only_after_a_day(push):
    """The pooled store needs both PCs up, so one off overnight is not a fault."""
    push(NOW)
    down = (1, "InternalError: no writable volumes")
    report, calls = push(NOW + publish.STALE - 1, down)
    assert len(calls) == 1 and report.failed == []
    assert "tried again next pass -- InternalError" in report.said[0]
    report, calls = push(NOW + publish.STALE, down)
    assert len(calls) == 1, "a failure leaves the push owed"
    assert report.failed == [
        "sports_betting: nothing published for over a day -- InternalError: no writable volumes"
    ]


def test_a_push_that_never_worked_is_found_out_a_day_after_its_first_try(push):
    assert push(NOW, (2, ""))[0].said == [
        "sports_betting: publish failed, tried again next pass -- exit 2"
    ]
    assert push(NOW + publish.STALE, (2, ""))[0].failed


@pytest.mark.parametrize("text", ["", "{not json", "[]", json.dumps({"sports_betting": 3})])
def test_a_record_that_does_not_read_is_no_record(tmp_path, text):
    path = tmp_path / "r.json"
    path.write_text(text, encoding="utf-8")
    assert publish.load(path) == {}
    assert publish.due(SPORTS, {}, NOW)


def test_last_words_of_a_silent_push_are_its_exit_code():
    assert publish.last_words(" \n", 3) == "exit 3"
