#!/usr/bin/env python3
"""Where the checkouts are, resolved from any checkout: static, box or agent CLI tree.

The projects root is the directory every registered checkout sits in, one level above a
static checkout. It used to be named by a VS Code workspace file's parent; that file is
retired, and every CLI takes the directory itself as `--root`.

Its own module, stdlib only, because both `sweep` and `project_registry` need it and
`sweep` reads the registry: kept in either, the other import was a cycle.

Pure: no answer here needs a file to exist, except that a detached agent CLI worktree is
recognised by its own `.git` pointer (`worktree_tiers.owning_checkout`).

Tested in `tests/test_projects_root.py`; `tests/test_sweep.py` still drives the
resolvers through `sweep`'s re-exports.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "hooks"))  # the vendored tier
import worktree_tiers

REPO_ROOT = Path(__file__).resolve().parents[1]

BOXES_DIR_NAME = worktree_tiers.BOXES_DIR_NAME
# The separator between project and topic in a box name (`devkit--fix-thing-0810`).
NAME_SEP = "--"


def cli_worktree_checkout(repo_root: Path) -> Path | None:
    """The checkout an agent CLI's worktree belongs to; None when `repo_root` is not one.

    A **nested** tier is matched on the directory names above `repo_root` rather than on
    anything git reports, so it stays pure and answers for a path that no longer exists.
    A **detached** one cannot: `codex --worktree` cuts `<CODEX_HOME>/worktrees/<hash>/`,
    where the digest names no checkout, so `worktree_tiers.owning_checkout` reads the
    worktree's own `.git` pointer instead. A Codex worktree already removed answers None
    and the caller treats it as an ordinary checkout, which by then it is.
    """
    return worktree_tiers.owning_checkout(repo_root)


def projects_root(repo_root: Path = REPO_ROOT) -> Path:
    """The directory the checkouts sit in, for a checkout at `repo_root`, box or not.

    One level above a static checkout -- but a **box** sits one level deeper, under
    `<root>/.worktrees/`, and an agent CLI's worktree under its checkout or outside it
    entirely. A box and an agent tree are exactly where an agent runs these scripts, and
    the naive `repo_root.parent` there named a directory holding no checkouts: five
    scripts broke that way, one of them silently, before this was one function.
    """
    inside = cli_worktree_checkout(repo_root)
    if inside is not None:
        return inside.parent
    parent = repo_root.parent
    return parent.parent if parent.name == BOXES_DIR_NAME else parent


def source_checkout(repo_root: Path) -> Path:
    """The permanent checkout `repo_root` belongs to -- itself, unless it is a box or an
    agent CLI's worktree.

    A script asking "which registered checkout am I?" from a box gets the box's name
    (`devkit--topic-0810`), which matches nothing in the registry -- and from one,
    `workspace-status.py` once reported **devkit itself** as "never vendored devkit".
    The project name is read off the box name rather than assumed, so this holds for a
    box cut from any project.
    """
    inside = cli_worktree_checkout(repo_root)
    if inside is not None:
        return inside
    parent = repo_root.parent
    if parent.name != BOXES_DIR_NAME:
        return repo_root
    return parent.parent / repo_root.name.split(NAME_SEP, 1)[0]


def from_flags(root: Path | None = None, repo_root: Path = REPO_ROOT) -> Path:
    """The projects root a CLI was pointed at: `--root`, else `projects_root(repo_root)`.
    The path does not have to exist."""
    return root if root is not None else projects_root(repo_root)


ROOT_HELP = "the directory the checkouts sit in (default: this checkout's)"


def add_flags(parser: argparse.ArgumentParser) -> None:
    """`--root` on `parser`, defaulting to None; `from_flags` turns it into a path."""
    parser.add_argument("--root", type=Path, default=None, help=ROOT_HELP)
