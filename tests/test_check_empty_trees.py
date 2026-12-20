"""checks/empty_trees_span.py: the measure robo QA failed devkit #1192's empty-tree reap
against."""

from __future__ import annotations

import subprocess
from pathlib import Path

import acceptance as ac
from support import load_script

span = load_script("checks/empty_trees_span.py")

CHECK = Path(__file__).resolve().parents[1] / ac.CHECKS_DIR / "empty-trees-let-go.toml"
DAY = span.QUIET_AFTER_HOURS * 3600


def test_only_a_quiet_unoccupied_tree_holding_nothing_is_counted(monkeypatch, tmp_path):
    quiet, recent, unread, busy, owns = (tmp_path / n for n in "abcde")
    monkeypatch.setattr(span, "holds_nothing", lambda tree: tree != owns)
    idle = {quiet: DAY, recent: DAY - 1, unread: None, busy: DAY * 9, owns: DAY * 9}
    left = span.kept([quiet, recent, unread, busy, owns], idle, {busy})
    assert left == [quiet]


def test_the_readings_count_trees_looked_at_and_trees_kept(tmp_path):
    assert span.readings([tmp_path, tmp_path], [tmp_path]) == {"trees": 2, "kept_empty": 1}
    assert span.readings([], []) == {"trees": 0, "kept_empty": 0}


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


def _repo(tmp_path: Path) -> Path:
    """A clone of a one-commit origin, `origin/HEAD` set, on a branch of its own."""
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    _git(
        origin,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "a",
    )
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True, capture_output=True)
    _git(clone, "switch", "-q", "-c", "agent/x")
    return clone


def test_holds_nothing_reads_the_tree_with_git(tmp_path):
    clone = _repo(tmp_path)
    assert span.holds_nothing(clone)
    (clone / "new.txt").write_text("x", encoding="utf-8")
    assert not span.holds_nothing(clone), "an untracked file is work"
    (clone / "new.txt").unlink()
    _git(
        clone,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "b",
    )
    assert not span.holds_nothing(clone), "a commit only this tree has"
    _git(clone, "switch", "-q", "--detach", "origin/main")
    assert not span.holds_nothing(clone), "a detached HEAD is another job's tree"
    assert not span.holds_nothing(tmp_path / "absent"), "git could not say"


def test_the_check_fails_on_one_kept_tree_and_on_an_empty_listing():
    check = ac.parse(CHECK.stem, CHECK.read_text(encoding="utf-8"))
    assert not check.problems and check.on == "DESKTOP-900MT6F"
    assert ac.judge(check, ac.readings("trees = 27\nkept_empty = 0\n")).passed
    assert not ac.judge(check, ac.readings("trees = 27\nkept_empty = 1\n")).passed
    assert not ac.judge(check, ac.readings("trees = 0\nkept_empty = 0\n")).passed
