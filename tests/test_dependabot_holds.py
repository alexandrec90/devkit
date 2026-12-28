"""`scripts/dependabot_holds.py`: what a `dependabot.yml` ignores by name, and until when."""

from __future__ import annotations

import datetime as _dt
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import dependabot_holds as dh

TODAY = _dt.date(2026, 12, 27)
CONFIG = """version: 2
updates:
  # A weekly entry, look again 2026-01-01 is nobody's date here.
  - package-ecosystem: docker-compose
    directory: /
    ignore:
      - dependency-name: "*"
        update-types:
          - "version-update:semver-major"
      # Nextcloud 35 supports 12.3 at most, so this waits: look
      # again 2027-03-26
      - dependency-name: "mariadb"
        update-types:
          - "version-update:semver-major"
      # Immich names the three together.
      - dependency-name: "*immich-app/immich-server"
      - dependency-name: "*immich-app/postgres"
      - dependency-name: polars  # look again 2027-01-02
    groups:
      all:
        patterns:
          - "*"
  - package-ecosystem: pre-commit
    ignore:
      - dependency-name: "*devkit*"
      - dependency-name: "python"
      - dependency-name: node
"""


def test_a_hold_carries_the_date_of_the_comment_above_it_or_on_its_line():
    """homelab, 2026-12-27: an ignore naming a service closed its gap, and no reading said
    that it was held or for how long."""
    assert dh.holds(CONFIG) == [
        dh.Hold("mariadb", "2027-03-26"),
        dh.Hold("*immich-app/immich-server"),
        dh.Hold("*immich-app/postgres"),
        dh.Hold("polars", "2027-01-02"),
    ]
    assert dh.holds(None) == []


def test_one_comment_speaks_for_every_name_under_it():
    config = (
        "ignore:\n  # why, look again 2027-02-01\n  - dependency-name: a\n  - dependency-name: b\n"
    )
    assert dh.holds(config) == [dh.Hold("a", "2027-02-01"), dh.Hold("b", "2027-02-01")]


def test_a_comment_does_not_reach_past_its_list():
    config = "# look again 2027-02-01\ngroups:\nignore:\n  - dependency-name: a\n"
    assert dh.holds(config) == [dh.Hold("a")]


@pytest.mark.parametrize(
    ("until", "good"),
    [
        ("", False),
        ("2027-13-01", False),
        ("2026-12-27", False),  # the day has come
        ("2026-12-28", True),
        ("2027-06-25", True),
        ("2027-06-26", False),  # past `LIMIT`: as good as no date
    ],
)
def test_a_hold_is_good_until_its_day_and_never_for_long(until, good):
    assert dh.Hold("a", until).good(TODAY) is good


def test_a_good_hold_covers_its_name_or_pattern_and_nothing_else():
    held = [dh.Hold("*immich-app/*", "2027-02-01"), dh.Hold("numpy")]
    assert dh.holding("ghcr.io/Immich-app/postgres", held, TODAY) == held[0]
    assert dh.holding("postgres", held, TODAY) is None
    assert dh.holding("numpy", held, TODAY) is None, "no date"
