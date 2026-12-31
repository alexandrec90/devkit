#!/usr/bin/env python3
"""Which delivery flow a project is in: `[delivery] flow` in its `.devkit.toml`.

`direct` is every project's flow by the owner's decision, and what the template writes:
nobody stands between a finished session and the default branch, and a red one is
reverted. A PR there merges as it opens unless it touches a `[delivery] guarded` path,
and `guarded = ["*"]` is every path (`is_checked`): each PR is formatted before its push
and merges itself once CI passes. The owner chose that on 2026-12-30, because every merge
that had to be undone cost another Claude session. `gated` is the older flow, where the
fix pass ships and nothing is reverted.

**Anything that cannot be read is `gated`.** A missing file, a broken one, a misspelt
value: the direct flow takes a gate away, so it is only ever entered on a clear yes.
`harness_config.DeliveryConfig` documents the field in the manifest's schema; this reads
it on its own because it is asked once per project on a two-minute job, and because the
checkout's `harness_config.py` is a vendored copy that may predate the field.

Devkit-only and not vendored: everything that asks is the fix pass or the ship task, which
run from devkit against every project's checkout. Tested in `tests/test_delivery.py`.
"""

from __future__ import annotations

import tomllib
from collections.abc import Iterable
from pathlib import Path

MANIFEST = ".devkit.toml"
GATED = "gated"
DIRECT = "direct"
# The `[delivery] guarded` entry that covers every path, and the branches it leaves out:
# `merge-dependabot-prs.py`'s own, which is vendored and cannot import this.
EVERYTHING = "*"
REVERT_PREFIX = "agent/revert-"


def flow(root: Path) -> str:
    """The flow the project at `root` is in: `DIRECT` when its manifest says so exactly,
    else `GATED`."""
    try:
        with (root / MANIFEST).open("rb") as manifest:
            data = tomllib.load(manifest)
    except (OSError, ValueError):  # `TOMLDecodeError` and a bad encoding are ValueErrors
        return GATED
    table = data.get("delivery")
    value = table.get("flow") if isinstance(table, dict) else None
    return DIRECT if value == DIRECT else GATED


def is_direct(root: Path) -> bool:
    """Whether the project at `root` is in the direct flow."""
    return flow(root) == DIRECT


def is_checked(root: Path) -> bool:
    """Whether every PR of the project at `root` waits for its gate: `EVERYTHING` in its
    `[delivery] guarded`. Unreadable is no: `flow` already reads that as gated."""
    try:
        with (root / MANIFEST).open("rb") as manifest:
            table = tomllib.load(manifest).get("delivery")
    except (OSError, ValueError):
        return False
    guarded = table.get("guarded") if isinstance(table, dict) else None
    return isinstance(guarded, list) and EVERYTHING in guarded


def checks_branch(root: Path, branch: str) -> bool:
    """`is_checked`, for a PR from `branch`: a revert the fix pass wrote never waits.

    Each commit of a red range is reverted on its own branch, so its gate stays red until
    the others have landed too, and one that waited would keep the red it takes off."""
    return is_checked(root) and not branch.startswith(REVERT_PREFIX)


def direct_projects(root: Path, projects: Iterable[str]) -> frozenset[str]:
    """The names in `projects` whose checkout under `root` is in the direct flow."""
    return frozenset(name for name in projects if is_direct(root / name))
