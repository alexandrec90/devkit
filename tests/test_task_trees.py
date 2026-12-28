"""`scripts/task_trees.py`: one failure is never two sessions' at once (6e6db16e)."""

from __future__ import annotations

import datetime as _dt
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import fix_reports
import task_trees
from after_merge_world import commit_file, git

NOW = _dt.datetime.now(_dt.UTC)
TASK = ".devkit-queue/job.toml"


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """A checkout with a queued task, and a worktree beside it."""
    main = tmp_path / "main"
    main.mkdir()
    git(main, "init", "-q", "-b", "main")
    git(main, "config", "user.email", "t@example.com")
    git(main, "config", "user.name", "t")
    commit_file(main, "README.md", "hello\n")
    git(main, "branch", "early")
    commit_file(main, TASK, 'agent = "x"\n')
    git(main, "update-ref", "refs/remotes/origin/main", "main")
    git(main, "worktree", "add", "-q", "-b", "agent/fix", str(tmp_path / "fixer"), "main")
    git(main, "worktree", "add", "-q", str(tmp_path / "early"), "early")
    return main


def intent(tree: Path) -> None:
    (tree / "logs").mkdir(exist_ok=True)
    (tree / "logs" / "ship-intent.md").write_text("Subject\n", encoding="utf-8")


def test_a_task_a_session_at_work_removed_is_that_sessions(checkout, tmp_path):
    def held() -> str:
        return task_trees.removed_in(checkout, TASK, "main", NOW)

    fixer = tmp_path / "fixer"
    intent(fixer)
    assert held() == "", "it still holds the file"
    (fixer / TASK).unlink()
    assert held() == "fixer"
    git(fixer, "commit", "-qam", "done")
    assert held() == "fixer", "committed, and not merged yet"
    (fixer / "logs" / "ship-intent.md").unlink()
    assert held() == "", "nobody is at work there"


def test_a_tree_cut_before_the_task_was_queued_has_removed_nothing(checkout, tmp_path):
    intent(tmp_path / "early")
    assert task_trees.removed_in(checkout, TASK, "main", NOW) == ""


def test_a_session_still_writing_is_at_work_before_it_has_an_intent(
    checkout, tmp_path, monkeypatch
):
    fixer = tmp_path / "fixer"
    monkeypatch.setattr(
        fix_reports, "active_transcript", lambda tree, now: tree.name == "fixer" or None
    )
    assert task_trees.at_work(checkout, NOW) == [(fixer, "agent/fix")]


def test_a_prompt_names_the_other_sessions_and_what_they_were_sent_at(checkout, tmp_path):
    fixer, early = tmp_path / "fixer", tmp_path / "early"
    intent(early)
    assert task_trees.naming("Go.", early) == "Go.", "its own tree is no other session"
    intent(fixer)
    fix_reports.stamp(fixer, "k", 'devkit ledger:\n "3" groups')
    said = task_trees.naming("Go.", early)
    assert said.startswith("Go. Other sessions are at work")
    assert "fixer (devkit ledger: '3' groups)" in said and "\n" not in said
    assert task_trees.naming("Go.", tmp_path / "nowhere") == "Go."


def test_a_long_list_of_sessions_is_cut(checkout, tmp_path, monkeypatch):
    many = [(tmp_path / f"t{n}", f"b{n}") for n in range(task_trees.NAMED + 2)]
    monkeypatch.setattr(task_trees, "at_work", lambda *a: many)
    said = task_trees.naming("Go.", checkout)
    assert "t0 (b0)" in said and ", and 2 more" in said and f"t{task_trees.NAMED}" not in said
