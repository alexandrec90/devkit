"""`scripts/desktop_lease.py`: one unattended session or test run at the desktop at a time."""

from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import desktop_lease as dl


def test_a_second_session_is_told_who_has_the_desktop(tmp_path):
    """110940cb: robo QA and an after-merge task were both told the PC was free."""
    assert dl.take("a", "after-merge-tray", 30, tmp_path, now=1000.0) is None
    other = dl.take("b", "qa-pathswitch", 30, tmp_path, now=1060.0)
    assert other is not None and other.who == "a"
    assert "after-merge-tray has the desktop, until " in str(other)
    assert dl.holder(tmp_path, now=1060.0) == other
    assert other == dl.Lease("a", "after-merge-tray", 1000.0 + 30 * 60)


def test_a_holder_renews_and_a_dead_ones_lease_runs_out(tmp_path):
    dl.take("a", "a", 30, tmp_path, now=0.0)
    assert dl.take("a", "a", 30, tmp_path, now=1700.0) is None
    assert dl.take("b", "b", 30, tmp_path, now=1900.0) is not None, "renewed at 1700"
    assert dl.holder(tmp_path, now=3500.0) is None
    assert dl.take("b", "b", 30, tmp_path, now=3500.0) is None


def test_only_the_holder_gives_it_back(tmp_path):
    assert not dl.release("a", tmp_path), "nobody has it"
    dl.take("a", "a", 30, tmp_path)
    assert not dl.release("b", tmp_path)
    assert dl.holder(tmp_path)
    assert dl.release("a", tmp_path)
    assert dl.holder(tmp_path) is None


@pytest.mark.parametrize("text", ["", "{", "[]", '{"who": "a"}'])
def test_a_file_that_does_not_parse_is_nobodys(tmp_path, text):
    path = tmp_path / dl.LEASE
    path.parent.mkdir()
    path.write_text(text, encoding="utf-8")
    assert dl.holder(tmp_path) is None
    assert dl.take("b", "b", 30, tmp_path) is None
    assert [each.name for each in path.parent.iterdir()] == [path.name], "no draft left"


def test_one_that_got_there_between_the_look_and_the_link_wins(tmp_path, monkeypatch):
    real = dl.os.link

    def beaten(draft, path):
        path.write_text('{"who": "b", "name": "b", "until": 9e9}', encoding="utf-8")
        real(draft, path)

    monkeypatch.setattr(dl.os, "link", beaten)
    other = dl.take("a", "a", 30, tmp_path, now=0.0)
    assert other is not None and other.who == "b"


def test_held_is_given_back_after_the_block_and_never_someone_elses(tmp_path):
    with pytest.raises(RuntimeError), dl.held("e2e", "e2e", 60, tmp_path) as other:
        assert other is None
        assert dl.holder(tmp_path)
        raise RuntimeError
    assert dl.holder(tmp_path) is None
    dl.take("a", "a", 30, tmp_path)
    with dl.held("e2e", "e2e", 60, tmp_path) as other:
        assert other is not None and other.who == "a"
    assert dl.holder(tmp_path)


def test_of_several_asking_at_once_one_is_given_it(tmp_path):
    with ThreadPoolExecutor(4) as pool:
        answers = list(pool.map(lambda who: dl.take(who, who, 30, tmp_path), "abcd"))
    assert answers.count(None) == 1


def test_a_file_that_cannot_be_written_or_removed_stops_nobody(tmp_path, monkeypatch):
    def refuse(*_args):
        raise PermissionError

    dl.take("a", "a", 30, tmp_path, now=0.0)
    monkeypatch.setattr(dl.os, "replace", refuse)
    assert dl.take("a", "a", 30, tmp_path, now=60.0) is None, "still its own"
    monkeypatch.setattr(dl.Path, "unlink", refuse)
    assert not dl.release("a", tmp_path)
