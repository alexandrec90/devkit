"""Tests for `scripts/suite_parts.py`: the suite in parts, and what a stopped run keeps.

`tests/test_run_tests.py` holds the runner to using it.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from support import load_script

suite_parts = load_script("scripts/suite_parts.py")


def test_parts_hold_every_test_file_once(tmp_path):
    (tmp_path / "tests" / "deep").mkdir(parents=True)
    names = [f"tests/test_{n:02}.py" for n in range(10)] + ["tests/deep/test_x.py"]
    for name in [*names, "tests/support.py"]:
        (tmp_path / name).write_text("", encoding="utf-8")
    dealt = suite_parts.parts(tmp_path, count=4)
    assert len(dealt) == 4
    assert sorted(f for part in dealt for f in part) == sorted(names)
    assert max(map(len, dealt)) - min(map(len, dealt)) <= 1


def test_parts_are_never_empty(tmp_path):
    assert suite_parts.parts(tmp_path) == [[]], "one run, of whatever pytest finds"
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text("", encoding="utf-8")
    assert suite_parts.parts(tmp_path) == [["tests/test_a.py"]]


@pytest.fixture
def repo(tmp_path) -> Path:
    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    (tmp_path / ".gitignore").write_text("logs/\n", encoding="utf-8")
    (tmp_path / "a.py").write_text("a = 1\n", encoding="utf-8")
    git("add", ".")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "one", "--no-verify")
    return tmp_path


def test_the_key_moves_with_any_code_and_not_with_a_log(repo):
    first = suite_parts.tree_key(repo)
    assert first and first == suite_parts.tree_key(repo)
    (repo / "logs").mkdir()
    (repo / "logs" / "x.log").write_text("ran", encoding="utf-8")
    assert suite_parts.tree_key(repo) == first
    (repo / "a.py").write_text("a = 2\n", encoding="utf-8")
    edited = suite_parts.tree_key(repo)
    (repo / "new.py").write_text("b = 1\n", encoding="utf-8")
    added = suite_parts.tree_key(repo)
    (repo / "new.py").write_text("b = 2\n", encoding="utf-8")
    assert len({first, edited, added, suite_parts.tree_key(repo)}) == 4


def test_the_key_moves_with_the_interpreter(repo, monkeypatch):
    first = suite_parts.tree_key(repo)
    monkeypatch.setattr(suite_parts.sys, "version", "3.99")
    assert suite_parts.tree_key(repo) != first


def test_no_key_where_git_cannot_say(tmp_path):
    def failed(cmd, **_kwargs):
        return subprocess.CompletedProcess(cmd, 128, b"", b"not a repository")

    def missing(cmd, **_kwargs):
        raise FileNotFoundError(cmd[0])

    assert suite_parts.tree_key(tmp_path, run=failed) is None
    assert suite_parts.tree_key(tmp_path, run=missing) is None


def stopped_after(count: int, ran: list[str]):
    """A runner killed as it starts its `count + 1`th group."""

    def one(group: list[str]) -> str:
        if len(ran) == count:
            raise KeyboardInterrupt
        ran.append(group[0])
        return "red" if group == ["a"] else ""

    return one


GROUPS = [["a"], ["b"], ["c"]]


@pytest.mark.parametrize(
    ("again", "expected"), [("k", ["c"]), ("other code", ["a", "b", "c"]), (None, ["a", "b", "c"])]
)
def test_a_stopped_run_goes_on_only_over_the_same_code(tmp_path, again, expected):
    record = tmp_path / "logs" / "progress.json"
    with pytest.raises(KeyboardInterrupt):
        suite_parts.run(GROUPS, stopped_after(2, []), record, "k")
    assert suite_parts.finished(record, "k") == {"a": "red", "b": ""}
    ran: list[str] = []
    assert suite_parts.run(GROUPS, stopped_after(9, ran), record, again) == ["red", "", ""]
    assert ran == expected
    assert not record.exists(), "a run that ended leaves nothing to go on from"


def test_a_run_with_no_key_records_nothing(tmp_path):
    record = tmp_path / "progress.json"
    with pytest.raises(KeyboardInterrupt):
        suite_parts.run(GROUPS, stopped_after(1, []), record, None)
    assert not record.exists()


@pytest.mark.parametrize("text", ["", "{", "[]", '{"key": "k", "done": []}'])
def test_a_record_that_cannot_be_read_is_no_record(tmp_path, text):
    record = tmp_path / "progress.json"
    record.write_text(text, encoding="utf-8")
    assert suite_parts.finished(record, "k") == {}
    assert suite_parts.finished(tmp_path / "gone.json", "k") == {}
