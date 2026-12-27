"""checks/release_adopted_once.py: the measure of a release adopted twice in one project."""

from __future__ import annotations

import datetime as dt

import pytest
from support import load_script

probe = load_script("checks/release_adopted_once.py")

SINCE = dt.datetime(2026, 12, 27, 17, tzinfo=dt.UTC)
NEVER = "0001-01-01T00:00:00Z"


def pr(number, opened, closed="", version="v0.11.173", repo="data-lake", title=""):
    return {
        "repository": {"name": repo},
        "title": title or f"Adopt devkit {version} (8 vendored file(s))",
        "number": number,
        "createdAt": f"2026-12-27T{opened}Z",
        "closedAt": f"2026-12-27T{closed}Z" if closed else NEVER,
        "state": "merged" if closed else "open",
    }


FIRST = pr(231, "17:33:59", "17:35:45")


@pytest.mark.parametrize(
    ("other", "expected"),
    [
        (pr(232, "17:34:01", "17:36:23"), ["data-lake #232 beside #231, v0.11.173"]),
        (pr(232, "17:34:01"), ["data-lake #232 beside #231, v0.11.173"]),
        (pr(232, "17:40:00", "17:41:00"), []),
        (pr(232, "17:34:01", version="v0.11.174"), []),
        (pr(232, "17:34:01", repo="radio"), []),
        (pr(232, "17:34:01", title="Fix what devkit v0.11.173 broke"), []),
        (pr(230, "16:59:00", "18:00:00"), []),
    ],
    ids=["merged", "still open", "after it closed", "release", "project", "no adoption", "before"],
)
def test_an_adoption_opened_beside_another_for_its_release_is_counted(other, expected):
    assert probe.adopted_twice([other, FIRST], SINCE) == expected


def test_only_the_releases_asked_about_count():
    pair = [FIRST, pr(232, "17:34:01")]
    assert probe.adopted_twice(pair, SINCE, {"v0.11.174"}) == []
    assert len(probe.adopted_twice(pair, SINCE, {"v0.11.173"})) == 1


def test_releases_count_from_the_one_that_first_carries_the_check(tmp_path):
    def git(*args):
        probe.git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@t", *args)

    git("init", "-q")
    git("commit", "-q", "--allow-empty", "-m", "root")
    git("tag", "v0.1.0")
    assert probe.counted(tmp_path)[1] is None
    check = tmp_path / probe.CHECK
    check.parent.mkdir()
    check.write_text("x = 1\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-q", "-m", "the fix")
    assert probe.counted(tmp_path)[1] == set()
    git("tag", "v0.1.1")
    since, releases = probe.counted(tmp_path)
    assert releases == {"v0.1.1"}
    assert dt.datetime.now(dt.UTC) - since < dt.timedelta(minutes=5)


def test_a_github_that_cannot_be_read_is_not_a_clean_reading(monkeypatch):
    failed = probe.subprocess.CompletedProcess((), 1, "", "no such host")
    monkeypatch.setattr(probe.subprocess, "run", lambda *_a, **_k: failed)
    with pytest.raises(RuntimeError, match="no such host"):
        probe.gh("search", "prs")


@pytest.mark.parametrize(("codes", "failed"), [((0, 0), 0), ((0, 2), 1)])
def test_the_two_runs_are_counted_from_what_they_say(tmp_path, monkeypatch, codes, failed):
    """The first run is really held until told: a script stands in for the adoption."""
    run = tmp_path / "run.py"
    run.write_text(
        f"import sys\nhold = len(sys.argv) > 3\nprint({probe.ADOPTING!r}, flush=True)\n"
        f"if hold:\n    sys.stdin.readline()\nsys.exit({codes[0]} if hold else {codes[1]})\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(probe, "__file__", str(run))
    assert probe.overlapping(tmp_path) == (1, 2, failed)
