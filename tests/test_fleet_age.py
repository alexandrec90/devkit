"""`scripts/fleet_age.py`: what has stood too long on one of the owner's PCs.

On 2026-12-28 desktop-b9fc8vp ran `postgres:18` and `ib-gateway:stable` from September, both
of them exactly what the projects' files said, and read as current.
"""

from __future__ import annotations

import datetime as _dt
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import fleet_age as fa
from fleet_versions import Build, Machine

NOW = _dt.datetime(2026, 12, 28, 12, 0, tzinfo=_dt.UTC)
DAY = _dt.timedelta(days=1)
PINS = {"p": ["postgres:18", "ghcr.io/g/ib:stable", "timescale/t:2.32.4-pg18"]}


def lines(
    *builds: tuple[str, ...], seen: dict | None = None, now=NOW, day="2026-11-20"
) -> tuple[str, ...]:
    """What is said of a PC running `builds`, with every tag now at `sha256:new`."""
    pc = Machine("pc", builds=tuple(Build(*build) for build in builds))
    seen = {} if seen is None else seen
    (found,) = fa.judged([pc], PINS, lambda _service: ("sha256:new", day), seen, now)
    return found.left


def test_a_floating_tag_pulled_before_its_newer_build_is_behind():
    old = ("p", "postgres", "18", "sha256:old")
    assert lines(old) == ("postgres 18 runs in p: 18 is now a newer build",)
    assert lines(("p", "ghcr.io/g/ib", "stable", "sha256:old"))
    assert lines(("p", "postgres", "18", "sha256:new")) == ()
    assert lines(("p", "library/postgres", "", "sha256:old")), "its tag moved on without it"


def test_a_newer_build_counts_once_it_has_been_out_for_three_weeks():
    """A tag built again each week is always days old: the first newer build is what counts."""
    old = ("p", "postgres", "18", "sha256:old")
    seen: dict = {}
    assert lines(old, seen=seen, day="2026-12-20") == ()
    later = NOW + fa.SETTLE
    assert lines(seen=seen, now=NOW + DAY) == (), "a stopped Docker starts no day again"
    assert lines(old, seen=seen, now=later, day="2027-01-17")
    assert lines(("p", "postgres", "18", "sha256:new"), seen=seen, now=later) == ()
    assert seen["builds"] == {}, "the update landed"


def test_an_image_from_september_is_behind_the_day_its_tag_was_built_again():
    """The real case: `postgres:18` was built again nine days before, so by the newer
    build's age alone the one from September had three weeks left, every month."""
    assert lines(("p", "postgres", "18", "sha256:old", "2026-09-18"), day="2026-12-19") == (
        "postgres 18 built 2026-09-18 runs in p: 18 is now a newer build",
    )
    assert lines(("p", "postgres", "18", "sha256:old", "2026-11-23"), day="2026-12-19") == ()
    assert lines(("p", "postgres", "18", "sha256:new", "2026-09-18")) == (), "nothing newer"


def test_a_release_the_file_has_moved_past_is_behind_and_a_major_is_said_elsewhere():
    seen: dict = {}
    old = ("p", "timescale/t", "2.32.3-pg18", "sha256:new")
    assert lines(old, seen=seen) == ()
    (said,) = lines(old, seen=seen, now=NOW + fa.SETTLE)
    assert "its file says 2.32.4-pg18" in said
    assert lines(("p", "postgres", "16", "sha256:old")) == ()


def test_an_image_no_file_names_is_left_out_and_one_nothing_can_tell_is_not():
    assert lines(("p", "p-app", "latest", "sha256:old"), ("q", "postgres", "18", "x")) == ()
    seen: dict = {}
    unknown = ("p", "postgres", "18", "")
    assert lines(unknown, seen=seen) == ()
    assert "nothing says" in lines(unknown, seen=seen, now=NOW + fa.SETTLE)[0]


def test_a_pc_off_at_every_reading_for_a_month_is_behind():
    """An old Node on a PC that is always off when asked would have passed for good."""
    seen: dict = {}
    off = Machine("alex-pc", state="off")

    def left(when: _dt.datetime, machine: Machine = off) -> tuple[str, ...]:
        (found,) = fa.judged([machine], {}, lambda _service: ("", ""), seen, when)
        return found.left

    assert left(NOW) == () == left(NOW + fa.OFF_LIMIT - DAY)
    assert left(NOW + fa.OFF_LIMIT) == ("off at every reading since 2026-12-28",)
    assert left(NOW + fa.OFF_LIMIT, Machine("alex-pc")) == ()
    assert left(NOW + fa.OFF_LIMIT + DAY) == (), "it was read a day ago"


def test_an_image_is_asked_about_once_however_many_run_it():
    asked = []

    def get(url, _headers):
        asked.append(url)
        body = {"config": {"digest": "sha256:c"}, "created": "2026-11-20T00:00:00Z"}
        return 200, {"Docker-Content-Digest": "sha256:new"}, json.dumps(body).encode()

    current = fa.registry(get)
    for name in ("postgres", "docker.io/library/postgres"):
        assert current(fa.Service(name, "18", "")) == ("sha256:new", "2026-11-20")
    assert len(asked) == 2, "its manifest and its config"
