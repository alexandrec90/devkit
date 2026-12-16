"""Suite-wide: no test's git reaches the repository a git hook was running for.

Git exports `GIT_DIR` and its siblings to every hook, and a `git -C <tmp>` honours them
over its cwd. So a suite run from inside a hook hands each fixture that builds a repo in
`tmp_path` the REAL one instead. That is not a failed assertion: fixtures committed into
the pushing worktree and moved its branch (2026-09-14), and a fixture's
`git config user.email t@example.invalid` landed in a checkout's own `.git/config`, where
it authored that machine's commits as `t` for three months (93327ada).

`run_push_gate.gate_env` strips them at the one runner known to leak them; this is the
suite refusing to act on them whoever runs it. At import, so it precedes every test
module's own import-time git, and in xdist's workers too.

A plugin, loaded by `addopts`, because this directory cannot hold a `conftest.py` and not
every test module imports `support`, which is where this used to be. The vendored hook
tests run in projects that have no such plugin, so their `conftest.py` carries its own
copy; `tests/test_run_push_gate.py` holds both to the gate's list.
"""

from __future__ import annotations

import os

LEAKED_GIT_VARS = (
    "GIT_DIR",
    "GIT_COMMON_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_CEILING_DIRECTORIES",
    "GIT_INDEX_VERSION",
    "GIT_PREFIX",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_QUARANTINE_PATH",
    "GIT_NAMESPACE",
    "GIT_CONFIG",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_GRAFT_FILE",
    "GIT_NO_REPLACE_OBJECTS",
    "GIT_REPLACE_REF_BASE",
    "GIT_SHALLOW_FILE",
)

for _leaked in LEAKED_GIT_VARS:
    os.environ.pop(_leaked, None)
