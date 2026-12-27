"""checks/adoption_is_no_attempt.py: what follows a failed check and a real merge."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from support import load_script

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import acceptance as ac

probe = load_script("checks/adoption_is_no_attempt.py")

CHECK = """
request = "r"
symptom = "s"
asked = "2026-12-27"
run = ["measure it"]
[measure.level]
max = 1
"""
EMPTY = "Adopt devkit v0.11.170 (6 vendored file(s)) (#160)"
PLAIN = "Adopt devkit v0.11.171 (2 vendored file(s)) (#161)"
MIXED = "Adopt devkit v0.11.172 (1 vendored file(s)) (#162)"


@pytest.fixture
def project(tmp_path):
    """A project whose origin holds an edited check and an adoption of each kind."""
    root = tmp_path / "d2-trader"
    root.mkdir()

    def git(*args):
        who = ("-c", "user.name=t", "-c", "user.email=t@t")
        subprocess.run(["git", *who, *args], cwd=root, check=True, capture_output=True)

    def commit(subject, **files):
        for name, text in files.items():
            path = root / name.replace("__", "/")
            path.parent.mkdir(exist_ok=True)
            path.write_text(text, encoding="utf-8")
        git("add", "-A")
        git("commit", "-q", "--allow-empty", "-m", subject)

    git("init", "-q")
    commit("root", app="1")
    commit("Check the levels", **{"checks__levels.toml": CHECK})
    commit(EMPTY)
    # The second file is the project's own, refreshed: no receipt lists it.
    commit(PLAIN, DEVKIT_VERSION="171", **{"ruff.toml": "a = 1"})
    commit(MIXED, DEVKIT_VERSION="172", app="2")
    commit("Change the app", app="3")
    git("update-ref", "refs/remotes/origin/HEAD", "HEAD")
    return root


def test_each_merge_is_read_as_its_kind(project):
    assert [(name, merge.subject) for _project, name, merge in probe.worth(project)] == [
        ("mixed", MIXED),
        ("plain", PLAIN),
        ("empty", EMPTY),
        ("attempt", "Check the levels"),
    ]
    assert [merge.subject for _p, _n, merge in probe.worth(project, 1)] == [PLAIN]


def test_a_replay_sends_a_checker_after_an_attempt_and_a_fixer_after_an_adoption(project):
    said = dict(probe.followed(job) for job in probe.worth(project))
    assert said == {
        "mixed": None,
        "plain": probe.After(second_checker=False, fixer_sent=True),
        "empty": probe.After(second_checker=False, fixer_sent=True),
        "attempt": probe.After(second_checker=True, fixer_sent=False),
    }


def test_an_adoption_read_as_an_attempt_is_counted_and_named(project, monkeypatch, capsys):
    """The replay goes through `tend`: with the rule gone, the count is what shows it."""
    replayed = ac.Seams.__init__

    def without_the_rule(self, **kwargs):
        replayed(self, **kwargs, adopted=lambda *_a: False)

    monkeypatch.setattr(ac.Seams, "__init__", without_the_rule)
    counts = probe.tally(probe.followed(job) for job in probe.worth(project))
    assert counts == {
        "empty_adoptions": 1,
        "empty_adoptions_blamed": 1,
        "plain_adoptions": 1,
        "plain_adoptions_blamed": 1,
        "adoptions_with_no_fixer": 2,
        "attempts": 1,
        "attempts_missed": 0,
        "adoptions_with_other_work": 1,
    }
    assert f"misread: d2-trader {probe.worth(project)[1][2].sha[:9]} {PLAIN}" in (
        capsys.readouterr().err
    )


def test_an_attempt_no_checker_follows_is_missed():
    after = probe.After(second_checker=False, fixer_sent=True)
    assert probe.tally([("attempt", after)])["attempts_missed"] == 1


def test_the_other_projects_are_those_with_checks_that_adopt_devkit(project):
    assert probe.others(project) == []
    (project.parent / "notes").mkdir()
    beside = project.parent / "beside"
    subprocess.run(["git", "clone", "-q", str(project), str(beside)], check=True)
    assert probe.others(project) == [], "it holds no receipt"
    (beside / "DEVKIT_FILES.json").write_text("{}", encoding="utf-8")
    probe.git(beside, "add", "-A")
    who = ("-c", "user.name=t", "-c", "user.email=t@t")
    probe.git(beside, *who, "commit", "-q", "-m", "x")
    probe.git(beside, "update-ref", "--no-deref", "refs/remotes/origin/HEAD", "HEAD")
    assert [found.name for found in probe.others(project)] == ["beside"]


def test_the_project_is_found_from_a_worktree_too(project):
    box = project / "boxes" / "one"
    probe.git(project, "worktree", "add", "-q", "--detach", str(box))
    beside = project.resolve()
    assert probe.neighbour(project, "d2-trader").resolve() == beside
    assert probe.neighbour(box, "d2-trader").resolve() == beside


def test_a_project_git_cannot_read_is_not_a_clean_reading(tmp_path):
    with pytest.raises(RuntimeError, match="git log failed"):
        probe.merges(tmp_path / ".." / tmp_path.name)
