"""checks/adoption_is_no_attempt.py: which real merges read as an attempt at a check."""

from __future__ import annotations

import subprocess

import pytest
from support import load_script

probe = load_script("checks/adoption_is_no_attempt.py")


@pytest.fixture
def project(tmp_path):
    """A project whose origin holds an empty adoption and an edited check."""

    def git(*args):
        who = ("-c", "user.name=t", "-c", "user.email=t@t")
        subprocess.run(["git", *who, *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    git("commit", "-q", "--allow-empty", "-m", "root")
    git("commit", "-q", "--allow-empty", "-m", "Adopt devkit v0.11.170 (6 vendored file(s)) (#160)")
    (tmp_path / "checks").mkdir()
    (tmp_path / "checks" / "levels.toml").write_text("x = 1\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-q", "-m", "Fix the levels")
    git("update-ref", "refs/remotes/origin/HEAD", "HEAD")
    return tmp_path


def test_merges_are_read_with_what_each_changed(project):
    found = [(subject, paths) for _sha, subject, paths in probe.merges(project)]
    assert found == [
        ("Fix the levels", ["checks/levels.toml"]),
        ("Adopt devkit v0.11.170 (6 vendored file(s)) (#160)", []),
    ]


def test_each_misread_merge_is_counted(project):
    made = [*probe.merges(project), (probe.PLAIN + "a3", "Adopt devkit v0.11.172", ["DEVKIT"])]
    assert probe.judge(made, lambda _before, _sha: False) == {
        "empty_adoptions": 1,
        "empty_adoptions_blamed": 1,
        "plain_adoptions": 1,
        "plain_adoptions_blamed": 1,
        "attempts": 1,
        "attempts_missed": 0,
    }
    right = probe.judge(made, lambda _before, sha: sha != made[0][0])
    assert (right["empty_adoptions_blamed"], right["plain_adoptions_blamed"]) == (0, 0)
    assert probe.judge(made, lambda *_a: True)["attempts_missed"] == 1


def test_the_project_is_found_from_a_worktree_too(project):
    box = project / "boxes" / "one"
    probe.git(project, "worktree", "add", "-q", "--detach", str(box))
    beside = (project.parent / "d2-trader").resolve()
    assert probe.neighbour(project, "d2-trader").resolve() == beside
    assert probe.neighbour(box, "d2-trader").resolve() == beside


def test_a_project_git_cannot_read_is_not_a_clean_reading(tmp_path):
    with pytest.raises(RuntimeError, match="git log failed"):
        probe.merges(tmp_path / ".." / tmp_path.name)
