"""Who else is at work in a project's worktrees, before a session is sent into another.

On 2026-12-28 an after-merge task was given a session while a fixer in a second tree was
finishing the same fix, and had already deleted that task's file there. The queue read the
task off origin, where it still stood, and neither prompt named the other session. So:

- a task whose file a session at work has removed waits for that session (`removed_in`).
  Merged, the file is gone and so is the task; dead, the task is sent as before;
- every session the pass opens is told which others are at work in the project (`naming`).

At work is a transcript somebody wrote within `fix_reports.QUIET_AFTER`, or an intent the
pass has yet to ship. Tested in `tests/test_task_trees.py`.
"""

from __future__ import annotations

import datetime as _dt
from collections.abc import Callable
from pathlib import Path

import agent_worktrees as aw
import fix_reports
import ship_intent
import sweep

GitFor = Callable[[Path], sweep.Git]
# How many are named: a prompt is a command line, whose length Windows limits.
NAMED = 6


def at_work(
    checkout: Path, now: _dt.datetime, git_for: GitFor = sweep.git_for
) -> list[tuple[Path, str]]:
    """`(tree, branch)` for each worktree of `checkout`'s repository in use, `checkout`
    left out. None where git cannot list them: that is another step's report."""
    listed = git_for(checkout)("worktree", "list", "--porcelain")
    if listed.returncode != 0:
        return []
    trees = [(Path(path), branch) for path, branch in aw.parse_worktree_list(listed.stdout)]
    return [
        (tree, branch)
        for tree, branch in trees
        if tree.is_dir()
        and tree.resolve() != checkout.resolve()
        and ((tree / ship_intent.INTENT_FILE).is_file() or fix_reports.active_transcript(tree, now))
    ]


def removed_in(
    checkout: Path, path: str, base: str, now: _dt.datetime, git_for: GitFor = sweep.git_for
) -> str:
    """The name of the tree in use whose session has removed the file `path`, or "".

    One cut before the file was added lacks it too, and has removed nothing: the commit the
    tree left `base` at says which."""
    for tree, _branch in at_work(checkout, now, git_for):
        if (tree / path).exists():
            continue
        git = git_for(tree)
        cut = git("merge-base", "HEAD", f"origin/{base}")
        at = str(cut.stdout or "").strip()
        if cut.returncode == 0 and git("cat-file", "-e", f"{at}:{path}").returncode == 0:
            return tree.name
    return ""


def naming(prompt: str, tree: Path, git_for: GitFor = sweep.git_for) -> str:
    """`prompt`, and after it the other sessions at work in `tree`'s project, if any."""
    others = at_work(tree, _dt.datetime.now(_dt.UTC), git_for)
    if not others:
        return prompt
    said = [
        f"{other.name} ({fix_reports.read_stamp(other).get('what') or branch or 'no branch'})"
        for other, branch in others[:NAMED]
    ]
    more = f", and {len(others) - NAMED} more" if len(others) > NAMED else ""
    words = " ".join(f"{', '.join(said)}{more}".replace('"', "'").split())
    return (
        f"{prompt} Other sessions are at work in this project now, each in its own worktree: "
        f"{words}. Before you change anything, read git status and git diff in any that could "
        "be at your problem. Where one already holds the fix, leave it to that session and "
        "say so in your intent."
    )
