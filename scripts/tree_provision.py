#!/usr/bin/env python3
"""Install a worktree's toolchain before a session opens in it.

A fresh worktree checks out tracked files only, so it has no `.venv` and no
`node_modules`. Fixers kept opening in trees like that -- four of five sessions in the
first fix-pass audit, and ibkr_trader's and devkit's in the first supervised run -- and
spent their opening turns on the bootstrap a script can do. `worktree.py provision
--yes` is the one verb that provisions any tree; without `--yes` it only prints the
plan, which is how the first session to follow "run the provisioning command" was left
without a `.venv`.

Split out of `fix-prs.py`, which calls it on every tree it opens a session in.

Tested in `tests/test_tree_provision.py`.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "hooks"))  # the vendored tier
import fix_reports
import harness_config
import sweep
import worktree_env

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKTREE = REPO_ROOT / "scripts" / "worktree.py"


def argv(tree: Path) -> list[str]:
    return [sweep.console_python(), str(WORKTREE), "provision", str(tree), "--yes"]


def frontend_missing(tree: Path) -> bool:
    """Whether the tree's frontend tier is on and its `node_modules` holds no finished
    install. That covers a missing directory and also a linked one: a `claude --worktree`
    tree's `node_modules` linked to an empty directory in its checkout, and `vite` could
    not start (fcf111b9)."""
    frontend = harness_config.load(tree).frontend
    return frontend.enabled and not worktree_env.node_modules_installed(
        tree / frontend.dir / "node_modules"
    )


def needs_provision(tree: Path) -> bool:
    """Whether the git hook left any of the tree's toolchain to install. The hook installs
    Python alone and marks the tree provisioned anyway, so its mark proves the `.venv` and
    nothing about `node_modules`: a roguelike tree came up with vitest unable to run."""
    if not (tree / worktree_env.PROVISIONED).is_file():
        return True
    return frontend_missing(tree)


# The ceiling on one `worktree.py provision`: its `uv sync` alone may take
# `worktree_env.PROVISION_TIMEOUT`, and a frontend's `npm ci` follows it.
PROVISION_BOUND = 2 * worktree_env.PROVISION_TIMEOUT


def provision(tree: Path, runner=None) -> bool:
    """Whether the tree's toolchain is installed. The session still goes on a failure --
    it may not need the toolchain -- and the failure is left in the tree's friction
    file, which the next pass files on the ledger: printed alone, it reached nobody.

    Run through `sweep.run_bounded`, so a caller's `sweep.until` ends it: run windowless
    and unbounded, a stalled `uv sync` held the fix pass's send step until the watchdog
    stopped the pass, and the session it was opening never started (565bf960,
    a545333b). Ended or refused by that deadline, it is the pass's clock, not the
    tree's friction.

    Read as UTF-8: the console code page could not decode a byte of `uv`'s output, and
    the reader thread's traceback in the pass's output read as the pass crashing.

    What runs, and where, is said before it starts: the output is captured, and a cold
    `uv sync` is minutes of nothing otherwise (1be306c4)."""
    print(f"  provisioning {tree} ({' '.join(argv(tree)[1:])})", flush=True)
    run = runner or sweep.run_bounded
    done = run(argv(tree), timeout=PROVISION_BOUND, encoding="utf-8", errors="replace")
    if done.returncode == sweep.TIMED_OUT and sweep.past_until():
        print(f"  provisioning {tree} stopped: the caller's deadline passed", file=sys.stderr)
        return False
    if done.returncode != 0:
        tail = " ".join(((done.stderr or "") + (done.stdout or "")).split())[-200:]
        print(f"  provisioning {tree} failed: {tail}", file=sys.stderr)
        if worktree_env.unresolvable(done.stderr, done.stdout):
            # The tree's own manifest, which its own gate fails on too: the project's.
            return False
        friction = tree / fix_reports.FRICTION_FILE
        friction.parent.mkdir(parents=True, exist_ok=True)
        with friction.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(f"- provisioning this tree failed before the session opened: {tail}\n")
        return False
    return True
