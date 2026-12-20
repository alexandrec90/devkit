"""Measure for checks/empty-trees-let-go.toml: are session trees that hold no commit of
their own let go?

devkit #1192 promises that a `.claude/worktrees` tree whose `HEAD` is entirely on
origin's default branch is reaped once it is clean and quiet. Robo QA on 2026-12-20 found
two such devkit trees on DESKTOP-900MT6F, 26 hours quiet, still standing, because each
branch had once had a merged PR at another head. This prints two `name = value` lines:

- `trees`: the session trees looked at, so an empty listing cannot read as a pass;
- `kept_empty`: trees with no commit off `origin/HEAD`, nothing in `git status`, no live
  session in them, and no transcript written for `QUIET_AFTER_HOURS` -- twice the
  reaper's own `QUIET_HOURS`, so a tree that only just went quiet is given a pass or two.

Idle is read with `session_trees.idle_seconds`, the transcript store the reaper reads,
because a tree's files say nothing about a session that sat in it reading. Stdlib only:
`acceptance.py` runs it with the machine's Python.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

DEVKIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DEVKIT / "scripts"))
sys.path.insert(0, str(DEVKIT / "scripts" / "hooks"))

QUIET_AFTER_HOURS = 24


def _git(tree: Path, *args: str) -> tuple[int, str]:
    try:
        done = subprocess.run(
            ["git", "-C", str(tree), *args],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""
    return done.returncode, done.stdout.strip()


def holds_nothing(tree: Path) -> bool:
    """On a branch, no commit of `HEAD` off origin's default branch, and `git status`
    empty. A detached `HEAD` is a tree another job drives (`disposable_tree.py`'s), which
    the reaper keeps on purpose, so it is not counted."""
    code, _ = _git(tree, "symbolic-ref", "-q", "HEAD")
    if code != 0:
        return False
    code, ref = _git(tree, "rev-parse", "--abbrev-ref", "origin/HEAD")
    if code != 0 or not ref.startswith("origin/"):
        return False
    code, count = _git(tree, "rev-list", "--count", "HEAD", "--not", ref)
    if code != 0 or count != "0":
        return False
    code, status = _git(tree, "status", "--porcelain")
    return code == 0 and not status


def kept(trees: list[Path], idle: dict[Path, float | None], occupied: set[Path]) -> list[Path]:
    """The `trees` that hold nothing and have been quiet past `QUIET_AFTER_HOURS`."""
    floor = QUIET_AFTER_HOURS * 3600
    return [
        tree
        for tree in trees
        if tree not in occupied
        and (idle.get(tree) or 0) >= floor
        and holds_nothing(tree)
    ]


def readings(trees: list[Path], left: list[Path]) -> dict[str, int]:
    return {"trees": len(trees), "kept_empty": len(left)}


def main() -> int:
    import bg_sessions
    import project_registry
    import projects_root
    import session_trees
    import sweep

    root = projects_root.projects_root(DEVKIT)
    trees: list[Path] = []
    for name in sweep.managed(project_registry.all_projects()):
        worktrees = root / name / ".claude" / "worktrees"
        if worktrees.is_dir():
            trees.extend(p for p in sorted(worktrees.iterdir()) if (p / ".git").exists())
    rows = [row for row in bg_sessions.listed(sweep.run_windowless) if bg_sessions.alive(row)]
    occupied = {tree for tree in trees if bg_sessions.in_tree(rows, tree)}
    idle = {tree: session_trees.idle_seconds(tree) for tree in trees}
    left = kept(trees, idle, occupied)
    for tree in left:
        print(f"kept: {tree}")
    for name, value in readings(trees, left).items():
        print(f"{name} = {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
