#!/usr/bin/env python3
"""Cross-project ship sweep: find work stranded across the workspace's checkouts.

One `/ship` run takes one checkout from "task finished" to "PR open". This walks
every checkout in the project registry (`projects.toml`) and reports which ones still have
work in them, so nothing sits forgotten on a branch (or, more often, forgotten on
the default branch) while attention is elsewhere.

There are two ways to finish a sweep, and which one to use is a real choice.

`/ship` runs per-repo with the diff in context and writes a commit message that
describes the change, because that is what a commit message is for. `--ship` here
runs unattended across the whole workspace and cannot do that: nothing reads the
diff, so it commits everything on the task branch under a message that describes
*the sweep*, and says so in the PR body. That is a worse PR and a
better outcome than the alternative it replaces, which was work sitting
uncommitted on a home branch for weeks because finishing the sweep needed an
agent per repo and attention had moved on.

Prefer `/ship` for work you intend to merge. Use `--ship` to make sure nothing is
stranded, then retitle or split the PRs it opens.

Modes:
  (default)   human-readable table -- the testing/inspection mode.
  --json      the same verdicts as JSON, for a driver to fan out over.
  --check     exit 1 when any repo needs action, 2 when any is blocked. For a
              caller that should fail loudly rather than print quietly.
  --branch    cut an `agent/...` branch under work stranded on a branch that
              cannot be shipped from -- a home branch, or a task branch the
              branch policy has retired. The rescue step, for work a hook
              could not stop landing on a home branch.
  --ship      commit what is on each task branch, push it, open its PR.
              The unattended alternative to `/ship` per repo. CLI only.
  --sync      park each worktree back on its home branch, fast-forward it to
              `origin/<default>`, and delete the task branches that have merged.
              Run unattended by `worktree.py reconcile` every 15 minutes.

**The reporting modes never touch a repository.** `--branch`, `--ship` and
`--sync` do, and all three print their plan and change nothing unless `--yes` is
also passed. `--branch` and `--sync` emit only git commands that refuse rather
than destroy: `merge --ff-only` never rewrites, `branch -d` never deletes
unmerged work, and there is no `-D` anywhere -- when `-d` refuses a branch whose
work is provably in the base, `--sync` corrects what it is asking rather than
forcing past the answer (see `sync_plan`). `--ship` is the one mode that
publishes -- it pushes and opens a
PR -- so it never force-pushes, never bypasses a hook, and touches only the task
branch it was already standing on.

The classification contract that makes "nothing stranded" checkable: `classify()`
is total -- every repo lands in exactly one verdict -- and every verdict except
`clean`/`skipped` has a non-empty `plan_for()`. Tested in `tests/test_sweep.py`.

Pure and stdlib-only. All git access goes through an injected callable so the
decision logic is unit-testable without spawning git.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import errno
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "hooks"))  # the vendored tier
import project_registry
import projects_root
import task_branch as tb
import worktree_tiers

REPO_ROOT = Path(__file__).resolve().parents[1]
# A file only devkit's own checkout has -- never vendored, never templated -- that marks
# the one checkout `follows` holds on `green`. It is the watchdog that holds it there.
DEVKIT_ONLY = Path("scripts") / "fix-pass-watchdog.py"

# Where the ephemeral tier keeps its boxes, relative to the projects root, re-exported
# off the tier list so `worktree.py` and the rest of this module's callers keep reading
# `sweep.BOXES_DIR_NAME` while only one file spells the directory. It moved to
# `worktree_tiers` because the copies that needed it could not reach here: that module is
# vendored and stdlib-only, and a Stop hook in a consuming project has no `sweep.py`.
BOXES_DIR_NAME = worktree_tiers.BOXES_DIR_NAME

# The OTHER worktree tiers, and they are not the boxes: no lease, no port, and they are
# where a `--worktree` session -- Claude's or Codex's -- and a remote Claude session put
# a worktree. `scripts/agent-worktree.py` is the local verb for them, and
# `scripts/hooks/worktree_tiers.py` owns where each runtime puts one -- imported rather
# than restated, because the shapes no longer share a parent walk: Claude's sits two
# levels under its checkout, Codex's sits outside it entirely.
CLI_WORKTREE_TIERS = worktree_tiers.TIERS

# The checkout resolvers, re-exported: they moved to `projects_root` so that
# `project_registry` -- which this module reads the registry through -- need not import
# this one. Callers keep spelling them `sweep.source_checkout` and the rest.
cli_worktree_checkout = projects_root.cli_worktree_checkout
source_checkout = projects_root.source_checkout
NAME_SEP = projects_root.NAME_SEP

# Checkouts this sweep does not manage. Empty since 2026-09-02, kept as a mechanism.
DEFAULT_EXCLUDE: frozenset[str] = frozenset()

Git = Callable[..., "subprocess.CompletedProcess[str]"]

# Windows only, and load-bearing for the scheduled reconcile pass.
#
# A process that has no console of its own gets Windows to allocate a **brand new
# console window** for every console child it spawns. `pythonw.exe` is exactly such a
# process, and it is what the scheduled `reconcile` runs under so the pass itself opens
# no window -- so without this flag, suppressing the parent's window turns one window
# every fifteen minutes into ~40 flickering open and shut, which is strictly worse than
# the thing it was meant to fix.
#
# Applied to every spawn in the reconcile path (git, gh, docker, the provision ladder)
# rather than only the obvious ones: the sheer count is what makes this visible, so a
# single unflagged call site inside a per-box loop brings the whole flicker back.
#
# `CREATE_NO_WINDOW` does not exist off Windows. `getattr` supplies zero there, the
# portable no-op, and keeps each `subprocess.run` call's keyword shape explicit enough
# for mypy to check on both platforms.
NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def run_windowless(*args, **kwargs) -> subprocess.CompletedProcess:
    """`subprocess.run` with `NO_WINDOW` ORed in: the default for an injectable runner.

    A `runner=subprocess.run` default is a spawn no call-site scan can see, and one put
    a Windows Terminal window on screen per project the upgrade pass wired
    (`temproot_wiring.wire`'s `uv lock`, 2026-09-28). ORed rather than set, so a caller
    that passes its own flags keeps them instead of raising on a duplicate keyword.
    """
    flags = kwargs.pop("creationflags", 0)
    return subprocess.run(*args, creationflags=flags | NO_WINDOW, **kwargs)


# Seconds a git call that talks to the remote (`NETWORK_VERBS`) and any `gh` call may
# take. Unbounded, a fetch stalled on the network or on a credential prompt nobody can
# see held the scheduled reconcile from 01:04 to 05:15, so every fire between was skipped
# or ended by the scheduler's own hour limit with no log written (fb1f5465).
NETWORK_TIMEOUT = 300
GH_TIMEOUT = 600
NETWORK_VERBS = frozenset({"fetch", "ls-remote", "pull"})
# `run_bounded`'s returncode for a call it ended, `timeout(1)`'s spelling.
TIMED_OUT = 124
# How long the ended tree is given to close its pipes before its output is abandoned.
KILL_GRACE = 10


# The `time.monotonic()` past which no `run_bounded` call runs on, whatever its own
# timeout: a caller's own stop, set with `until`. None outside one. Always the earliest
# of `_deadlines`, the open `until` blocks' own, which `_deadlines_lock` guards.
_until: float | None = None
_deadlines: list[float] = []
_deadlines_lock = threading.Lock()


@contextmanager
def until(deadline: float | None) -> Iterator[None]:
    """Every `run_bounded` inside -- each `gh_for` and `git_for` call -- ends by
    `deadline` (a `time.monotonic()`), or is not started past it (`TIMED_OUT` either
    way); None adds no bound. Nested, the earlier deadline holds.

    A per-call timeout bounds one call, not a step that makes many: on 2026-10-08 the
    fix pass's `verify` read took eleven minutes and its `collect` read was still running
    twelve minutes later, each `gh` call inside its own 600 s, and the watchdog stopped
    the pass with no record written (2e2e7804).

    The bound is the process's, so a pool's workers inside a block are held to it. Each
    block adds and removes only its own deadline: restoring what it saw on entry left a
    racing thread's deadline set for good once two blocks ended out of order, and every
    later test on that worker inherited it (2026-11-11).
    """
    if deadline is None:
        yield
        return
    global _until
    with _deadlines_lock:
        _deadlines.append(deadline)
        _until = min(_deadlines)
    try:
        yield
    finally:
        with _deadlines_lock:
            _deadlines.remove(deadline)
            _until = min(_deadlines, default=None)


def deadline() -> float | None:
    """The `time.monotonic()` the open `until` blocks end by, None outside one: for a
    runner that is not `run_bounded` and has to end by it too (`ship_intent.run_quiet`)."""
    return _until


def past_until() -> bool:
    """Whether `until`'s deadline has passed: what a `TIMED_OUT` inside it owes to the
    clock rather than to the call."""
    return _until is not None and time.monotonic() >= _until


def _within_until(timeout: float | None) -> float | None:
    """`timeout` cut to what is left before `until`'s deadline; never below zero."""
    if _until is None:
        return timeout
    left = max(_until - time.monotonic(), 0.0)
    return left if timeout is None else min(timeout, left)


class ProgramMissing(FileNotFoundError):
    """A command whose program is not on PATH, so it could not be started at all.

    Named apart from any other `FileNotFoundError` because its cause is the machine, not
    the code that ran it: on 2026-11-23 a session's `winget install --force Git.Git` took
    `git` off PATH for two minutes, and the fix pass filed its drift, migrate and send
    steps as three crashes, each `[WinError 2] The system cannot find the file specified`
    with no word of which file (8fec5e52, 2522950b, b48af335)."""

    def __init__(self, program: str):
        said = f"{program!r} could not be started: it is not on PATH"
        super().__init__(errno.ENOENT, said, program)
        self.program = program


def program_missing(argv: list[str], env: Mapping[str, str] | None = None) -> ProgramMissing | None:
    """`ProgramMissing` for `argv` when its program does not resolve on the PATH it ran
    with (`env`'s, else this process's); `None` when it does, so a missing `cwd` or a
    file the program itself could not find keeps its own error."""
    if not argv:
        return None
    path = next((v for k, v in env.items() if k.upper() == "PATH"), None) if env else None
    program = str(argv[0])
    return ProgramMissing(program) if shutil.which(program, path=path) is None else None


def closed_path(
    env: Mapping[str, str] | None, windows: bool = sys.platform == "win32"
) -> Mapping[str, str] | None:
    """`env` with a PATH `cmd.exe` can search; `env` itself when it already is one.

    One double quote left open anywhere in PATH and `cmd.exe` finds no program on it at
    all, the entries before the quote included, while Python and PowerShell go on finding
    every one. An installer left `...\\WireGuard";` in desktop-ml5f3pj's machine PATH, and
    each queued `python ...` there failed as "'python' is not recognized" (14c6ea90).
    `gh` misses a git listed after the quote the same way (aaf27352), so `log-wrap.py`
    repeats this rule for every job it runs.
    Balanced quotes are legal, and off Windows a quote is a character like any other.
    """
    source = os.environ if env is None else env
    name = next((key for key in source if key.upper() == "PATH"), None)
    if not windows or name is None or source[name].count('"') % 2 == 0:
        return env
    return {**source, name: source[name].replace('"', "")}


# Where Windows' sshd tells the shell of a login which kind each of its own handles is.
SSHD_HANDLES = "_POSIX_FD_STATE"


def child_env(env: Mapping[str, str] | None) -> Mapping[str, str] | None:
    """`env` as a command devkit starts may have it: `closed_path`, less `SSHD_HANDLES`.

    An `ssh` started anywhere under an SSH login believes that variable of its own handles,
    and where they are a pipe or a file instead it hangs once the far end writes twice. So
    a command that ran `ssh` was fine from the scheduler and hung for a fixer who ran it
    over SSH (2367be02)."""
    source = os.environ if env is None else env
    if any(key.endswith(SSHD_HANDLES) for key in source):
        env = {key: value for key, value in source.items() if not key.endswith(SSHD_HANDLES)}
    return closed_path(env)


def run_bounded(
    argv: list[str], timeout: float | None, **kwargs
) -> subprocess.CompletedProcess[str]:
    """`argv` run captured, window-less and unchecked, ended **with its whole process
    tree** at `timeout` seconds (returncode `TIMED_OUT`); `None` is unbounded. Inside
    `until`, the deadline bounds it too, and past it the call is not started.

    Not `subprocess.run(timeout=)`: on its timeout that kills the direct child only and
    then reads its pipes to the end, unbounded, on Windows -- and `git fetch`'s
    `git-remote-https`, or the `gh` a wrapper started, still holds them. The bound would
    stop the clock and leave the wait.

    Decoded as UTF-8, which is what git and gh write, never with the locale's codec:
    outside UTF-8 mode on Windows that is cp1252, and the workspace drift check (since
    retired) read every em dash in a committed task as mojibake (caff6e06).
    """
    timeout = _within_until(timeout)
    if timeout is not None and timeout <= 0:
        said = "not started: past the caller's deadline"
        return subprocess.CompletedProcess(argv, TIMED_OUT, "", said)
    kwargs = {"encoding": "utf-8", "errors": "replace", **kwargs}
    kwargs["env"] = child_env(kwargs.get("env"))
    # ORed like `run_windowless`'s: a caller's own flags (a priority class) are kept.
    flags = kwargs.pop("creationflags", 0)
    try:
        if timeout is None:
            return run_windowless(
                argv, capture_output=True, check=False, creationflags=flags, **kwargs
            )
        process = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=flags | NO_WINDOW,
            start_new_session=sys.platform != "win32",
            **kwargs,
        )
    except FileNotFoundError as exc:
        missing = program_missing(argv, kwargs.get("env"))
        if missing is None:
            raise
        raise missing from exc
    try:
        out, err = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _end_tree(process)
        try:
            out, err = process.communicate(timeout=KILL_GRACE)
        except subprocess.TimeoutExpired:
            out, err = "", ""
        said = f"{err or ''}\ntimed out after {timeout:g}s; ended it and its children"
        return subprocess.CompletedProcess(argv, TIMED_OUT, out or "", said.strip())
    return subprocess.CompletedProcess(argv, process.returncode, out, err)


def run_to_files(
    argv: str | list[str], timeout: float, **kwargs
) -> subprocess.CompletedProcess[str]:
    """`run_bounded` for a command whose children may outlive it: the output goes to
    temporary files and the wait is on the process, not on its pipes.

    A pipe stays open while anything holds its write end, so a command that exits 0 and
    leaves a server running looked like a command still running, until its timeout called
    a success a failure. `kwargs` go to `Popen`; a process still running at `timeout` is
    ended with its tree, returncode `TIMED_OUT`.
    """
    kwargs["env"] = child_env(kwargs.get("env"))
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        process = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=err,
            creationflags=NO_WINDOW,
            start_new_session=sys.platform != "win32",
            **kwargs,
        )
        try:
            code = process.wait(timeout=timeout)
            ended = ""
        except subprocess.TimeoutExpired:
            _end_tree(process)
            code, ended = TIMED_OUT, f"\ntimed out after {timeout:g}s; ended it and its children"
        out.seek(0)
        err.seek(0)
        said = [f.read().decode("utf-8", "replace").replace("\r\n", "\n") for f in (out, err)]
    return subprocess.CompletedProcess(argv, code, said[0], (said[1] + ended).lstrip("\n"))


def _end_tree(process: subprocess.Popen) -> None:
    """End `process` and every descendant: `taskkill /T` on Windows, the session's
    process group elsewhere (`run_bounded` started it as a group leader)."""
    try:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                capture_output=True,
                timeout=60,
                check=False,
                creationflags=NO_WINDOW,
            )
        else:
            os.killpg(process.pid, 9)
    except (OSError, subprocess.TimeoutExpired):
        pass
    process.kill()


def console_python() -> str:
    """The console interpreter beside `sys.executable`, for spawning a Python child.

    `NO_WINDOW` is necessary and **not sufficient**, and the gap between the two is
    what put a sixteen-second `ensurepip` window on screen every night. Windows
    ignores `CREATE_NO_WINDOW` for a **GUI-subsystem** child: `pythonw.exe` has no
    console to suppress, so the flag is a no-op there and the child is left
    console-*less* -- which is precisely the condition that makes Windows allocate a
    fresh visible console for each of *its* children. The flag protects the one hop it
    is passed to and then loses the entire subtree behind it.

    A console-subsystem child spawned with `CREATE_NO_WINDOW` gets a real console that
    is merely hidden, and **every descendant inherits it**. One flagged hop to
    `python.exe` therefore covers `-m venv` and the `ensurepip` it re-spawns, `-m
    pre_commit` and each hook under it, and whatever a delegate script reaches -- none
    of which take a `creationflags` argument from here.

    So under a scheduled job, where `sys.executable` *is* `pythonw.exe`, spawn a Python
    child as `console_python()` with `creationflags=NO_WINDOW`; neither alone is
    enough. Everywhere else `sys.executable` already names a console interpreter and
    this is the identity.
    """
    executable = Path(sys.executable)
    if executable.name.lower() != "pythonw.exe":
        return sys.executable
    console = executable.with_name("python.exe")
    # An embedded install could ship `pythonw.exe` with no console twin. Falling back
    # keeps the spawn working -- with a window -- rather than raising from a hook.
    return str(console) if console.exists() else sys.executable


# --- verdicts ---------------------------------------------------------------
# Ordered roughly by how much attention each needs.
BLOCKED = "blocked"  # a human has to look; the sweep will not guess
NEEDS_BRANCH = "needs-branch"  # work sitting on a branch it cannot be shipped from
NEEDS_REBRANCH = "needs-rebranch"  # work on a task branch the policy has retired
READY = "ready"  # task branch with content -- /ship it
NEEDS_PR = "needs-pr"  # task branch pushed, PR may not exist
PARKED = "parked-branch"  # task branch pushed and its PR is open -- sync it home
NEEDS_PULL = "needs-pull"  # clean on its home branch, just behind
SPENT = "spent-branch"  # parked on a task branch with nothing on it -- sync it home
CLEAN = "clean"  # nothing to do
SKIPPED = "skipped"  # not a git checkout

# Verdicts that mean "there is work here". `--check` exits non-zero on these.
ACTIONABLE: frozenset[str] = frozenset({
    BLOCKED, NEEDS_BRANCH, NEEDS_REBRANCH, READY, NEEDS_PR, PARKED, NEEDS_PULL, SPENT
})  # fmt: skip
# Verdicts with no next action. Every *other* verdict must yield a plan.
TERMINAL: frozenset[str] = frozenset({CLEAN, SKIPPED})

# Verdicts each mutating mode acts on. Pairwise disjoint by construction:
# `--branch` moves work onto task branches, `--ship` commits and publishes it,
# `--sync` tidies up once the resulting PRs have merged, and none touches a repo
# another one owns.
BRANCHABLE: frozenset[str] = frozenset({NEEDS_BRANCH, NEEDS_REBRANCH})
SHIPPABLE: frozenset[str] = frozenset({READY, NEEDS_PR})
SYNCABLE: frozenset[str] = frozenset({SPENT, PARKED, NEEDS_PULL, CLEAN})

# How many changed paths the generated PR body lists before it summarises the
# rest. A sweep that parks a long-neglected tree can carry hundreds; the point of
# the list is to make the PR skimmable, and past this it stops being.
PR_BODY_FILE_LIMIT = 50

# The `-<mmdd>` stamp `tb.branch_name` appends, plus its `-N` collision suffix.
# Stripped to recover the topic a task branch was named for.
_DATE_SUFFIX_RE = re.compile(r"-\d{4}(?:-\d+)?$")

# Per-worktree marker recording which branch this worktree calls home, written
# under the worktree's own git dir (`git rev-parse --git-path`) so two worktrees
# of one repo get separate values -- the same mechanism `tb.worktree_file` resolves.
# Needed because a *linked* worktree cannot park on the default branch: git allows
# one checkout of a branch at a time, and the primary worktree already holds it.
ANCHOR_MARKER_NAME = "agent-anchor"


@dataclass(frozen=True)
class State:
    """Everything the classifier needs about one checkout.

    Built by `inspect()` from git, or by hand in tests. `behind`/`ahead` are
    measured against `origin/<default_branch>`; `unpushed` against the branch's
    own upstream (-1 when it has none, which is different from 0).

    The fields after `remote_url` exist for `--sync`, which has to decide where a
    worktree goes *after* its task branch is spent -- a question the report modes
    never ask.
    """

    name: str
    path: str = ""
    is_git: bool = True
    host: str = "other"
    default_branch: str = ""
    # The ref a sync fast-forwards to when it is not `origin/<default_branch>`: see `follows`.
    follows: str = ""
    branch: str = ""
    dirty: int = 0
    # How many of `dirty` git does not track. They hold a tree against a reap as any work
    # does, and a home branch against a sync not at all (`classify_home`).
    untracked: int = 0
    # The changed paths behind `dirty`, for the generated PR body. Empty is a
    # legitimate value for a hand-built State: the body degrades to the count.
    dirty_files: tuple[str, ...] = ()
    # How many porcelain paths `real_changes` dropped -- tracked files git reports as
    # ` M` and shows no diff for. Zero for every honest checkout, and never a reason to
    # hold anything: it is `dirty` that answers "is there work here". It is carried
    # because `git worktree remove` runs its own check with *status* semantics, so a
    # box this file calls clean is one git refuses to remove. See
    # `worktree.reap_plan`, which is the only reader.
    phantom_dirty: int = 0
    # The unstaged (` M`) half of those phantoms, by path: what `sync_plan` restores
    # before its merge, which git refuses over them as it does over a real edit.
    phantom_files: tuple[str, ...] = ()
    behind: int = 0
    ahead: int = 0
    upstream: str = ""
    unpushed: int = -1
    # True when this branch has an upstream *configured* that no longer resolves --
    # it was pushed once and `origin/<branch>` has since been deleted. `upstream` is
    # "" for that case and for a branch that was never pushed at all, so without this
    # the two are indistinguishable, and one of them is stranded work.
    upstream_gone: bool = False
    # True when GitHub has a *merged* PR for this branch name. The second, authoritative
    # answer to the same question `upstream_gone` asks cheaply -- see `is_retired`.
    pr_merged: bool = False
    # True when GitHub has an *open* PR for this branch name. Only ever read for a
    # checkout that is otherwise `needs-pr` -- see `has_open_pr` and `classify`.
    pr_open: bool = False
    remote_url: str = ""
    # True for a linked worktree (`.git` is a file, not a directory).
    linked: bool = False
    # This worktree's recorded home branch, from ANCHOR_MARKER_NAME; "" when unset.
    anchor: str = ""
    # Local branch names, and the managed task branches already merged into
    # origin/<default_branch> -- what `--sync` deletes.
    local_branches: tuple[str, ...] = ()
    merged_task_branches: tuple[str, ...] = ()
    # Local branches carrying commits their own upstream lacks. `branch -d` asks
    # about the upstream rather than about the base branch, so these are exactly
    # the branches it refuses to delete however merged they are -- see `sync_plan`.
    ahead_of_upstream: tuple[str, ...] = ()
    # Branches checked out in *any* worktree of this repo, this one included.
    # Reaping is repo-wide but a checkout is per-worktree, so without this a
    # sibling's live branch looks like a merged branch nobody is using.
    worktree_branches: tuple[str, ...] = ()
    # Absolute path to the ref store behind this checkout. Linked worktrees of one
    # repo share it; two clones of one remote do not. Keys `dedupe_reaps`.
    git_common_dir: str = ""


@dataclass
class Result:
    """A classified checkout: its state, its verdict, and what to do about it."""

    state: State
    verdict: str
    reason: str
    plan: list[str] = field(default_factory=list)


# The label that marks a PR as mergeable without a human: `worktree.py reconcile
# --merge --merge-label automerge` merges it locally, and the vendored
# `dependabot-automerge.yml` merges it server-side once the PR Gate passes. Only
# someone with write access can apply a label, which is what makes it an
# authorization rather than a request.
AUTOMERGE_LABEL = "automerge"
AUTOFIX_LABEL = "autofix"
# A project in the direct flow (`delivery.py`): merge with no gate consulted, where
# `automerge` means once the gate passes. The drain job is what acts on it.
MERGE_NOW_LABEL = "merge-now"

# Colour and description per label `ensure_pr` may need to create. The `automerge`
# spelling matches `dependabot-automerge.yml`'s `gh label create` exactly -- both
# use `--force`, so two spellings would flip the label back and forth per run. Anything
# else that creates `merge-now` has to spell it exactly as this does, for the same reason.
LABEL_SPECS: dict[str, tuple[str, str]] = {
    AUTOMERGE_LABEL: ("0e8a16", "PR the harness may merge once the gate passes"),
    AUTOFIX_LABEL: ("1d76db", "Mechanical changes produced by a repository task"),
    MERGE_NOW_LABEL: ("d93f0b", "PR the harness merges now, with no gate consulted"),
}


@dataclass(frozen=True)
class Plan:
    """A mutation `--branch`/`--sync` would perform on one checkout.

    `steps` are git argv fragments (no `git`, no `-C <path>` -- the runner binds
    those), run in order, stopping at the first failure. `anchor` is the branch to
    record in ANCHOR_MARKER_NAME afterwards, "" for none. A non-empty `refusal`
    means do nothing at all and say why: an empty `steps` with no refusal is the
    already-correct case, which is not the same thing.

    `pr_title` is the one action that is not git: non-empty means open (or reuse)
    a PR once every step has succeeded. It is a separate field rather than
    another entry in `steps` so that `steps` stays homogeneous -- every existing
    caller, renderer and safety test reads it as "git argv and nothing else", and
    a `gh` fragment hiding in there would quietly falsify all of them.

    `pr_labels` are applied to the PR whether it was created or reused -- a reused
    PR may predate the caller learning to label -- and each is created in the repo
    first, because both `gh pr create --label` and `gh pr edit --add-label` fail
    outright on a label the repo has never carried.
    """

    steps: tuple[tuple[str, ...], ...] = ()
    anchor: str = ""
    refusal: str = ""
    pr_title: str = ""
    pr_body: str = ""
    pr_head: str = ""
    pr_base: str = ""
    pr_labels: tuple[str, ...] = ()

    @property
    def acts(self) -> bool:
        """True when this plan would change something -- steps, a PR, or both."""
        return bool(self.steps or self.pr_title)


# --- pure helpers -----------------------------------------------------------


# The machine setting that names the projects nothing should be in flight for: a list of
# checkout names in this PC's `.devkit-machine.json` (`project_registry.MACHINE_KEYS`).
# A project on hold gets no scheduled work -- `upgrade-project.py --all` passes over it,
# and a box that exists for it at all is reported stranded by `worktree.py` at any age.
# The 2026-08-30 audit found the nightly upgrade sweep had cut boxes for two paused
# projects and left them holding a vendored-tier bump nobody was going to ship.
ON_HOLD_SETTING = "devkit.onHold"


def held(names: object) -> frozenset[str]:
    """`ON_HOLD_SETTING`'s value, as stored, as checkout names; nothing for any other
    shape -- an absent or misshapen setting is "nothing on hold", never an error. Read
    off this PC's machine file by `worktree.on_hold_projects`."""
    if not isinstance(names, list):
        return frozenset()
    return frozenset(name for name in names if isinstance(name, str) and name)


def managed(names: list[str], exclude: frozenset[str] | None = None) -> list[str]:
    """`names` -- the registry, `project_registry.all_projects()` -- minus `exclude`,
    `DEFAULT_EXCLUDE` unless given. Resolved at call time: a default argument would bind
    the set at import time.
    """
    exclude = DEFAULT_EXCLUDE if exclude is None else exclude
    return [name for name in names if name not in exclude]


def select(names: list[str], only: list[str] | None) -> tuple[list[str], list[str]]:
    """`(kept, unknown)` -- the checkouts to sweep, and any `--only` name that is not one.

    Unknown names are returned rather than ignored. A typo'd `--only caramelli` that
    silently swept nothing would report "nothing stranded", which is the one answer
    this tool must never give wrongly.
    """
    if not only:
        return names, []
    # Both `--only=a,b` and the repeatable `--only a --only b` normalize here.
    wanted = {name.strip() for value in only for name in value.split(",") if name.strip()}
    return [name for name in names if name in wanted], sorted(wanted - set(names))


def remote_host(url: str) -> str:
    """Which forge a remote URL points at -- decides which PR API `/ship` uses."""
    lowered = url.lower()
    if "github.com" in lowered:
        return "github"
    if "dev.azure.com" in lowered or "visualstudio.com" in lowered:
        return "azure"
    return "other" if lowered else "none"


def parse_porcelain(text: str) -> tuple[str, ...]:
    """Changed paths from `git status --porcelain`, in the order git reports them.

    The count of these is `State.dirty`; the paths themselves are what the
    generated PR body lists. Each line is `XY <path>`, so the path starts at
    column 3. A rename reads `R  old -> new`; the new path is the one that
    exists afterwards, so that is the side kept.
    """
    paths: list[str] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        path = line[3:].strip() if len(line) > 3 else line.strip()
        if " -> " in path:
            path = path.split(" -> ", 1)[1].strip()
        path = _unquote(path)
        if path:
            paths.append(path)
    return tuple(paths)


def _unquote(path: str) -> str:
    """Strip the quotes git wraps a path in when it holds a space or non-ASCII byte.

    Display only: they would read as part of the name in the PR body, and they would
    stop a `git status` path matching the same path as `git diff` printed it.
    """
    path = path.strip()
    if len(path) > 1 and path.startswith('"') and path.endswith('"'):
        path = path[1:-1]
    return path


def untracked_paths(text: str) -> frozenset[str]:
    """The `??` paths in `git status --porcelain` output.

    Separated from the rest because they are the half `git diff` cannot see: an
    untracked file is real work and has no diff against anything.
    """
    lines = [line for line in text.splitlines() if line.startswith("??")]
    return frozenset(parse_porcelain("\n".join(lines)))


def real_changes(porcelain: str, diffed: Iterable[str]) -> tuple[str, ...]:
    """`parse_porcelain`'s paths, minus tracked ones that carry no actual diff.

    **`git status --porcelain` and `git diff` can disagree, and only the second one is
    about content.** Status compares the working file against the index entry; a tool
    that rewrites a file byte-differently but *equivalently* -- detect-secrets
    regenerating `.secrets.baseline`, anything that lands CRLF where a `text=auto,
    eol=lf` attribute normalises it back -- leaves a path git reports as ` M` and
    `git diff --quiet` reports as clean. `git update-index --refresh` does not clear it,
    so it survives every later read.

    That divergence was not cosmetic. `State.dirty` is what `worktree.reapable` asks
    through `holds_uncommitted`, and that gate is tested **before** every case that
    destroys -- so a box whose only change was one of these phantoms was held forever:
    not on a merged PR, not under disk pressure, not at any age. Two carameli boxes
    whose PRs had merged days earlier were found holding a port slot apiece on nothing
    but a rewritten `.secrets.baseline`, and with the registry full the next box preview
    died on `all 16 port slots are in use`. It is the same
    leak `reapable`'s docstring records for husks and squash merges, arriving from a
    third direction.

    `diffed` is what `git diff --name-only HEAD` named -- staged and unstaged tracked
    changes, after git's own filters. A porcelain path survives if git can show a diff
    for it or if it is untracked. Order is preserved, because these paths are what the
    generated PR body lists.

    Fails towards **keeping** work: a caller that cannot run the diff passes every
    porcelain path through, which is exactly the old behaviour.
    """
    keep = {_unquote(path) for path in diffed if path.strip()} | untracked_paths(porcelain)
    return tuple(path for path in parse_porcelain(porcelain) if path in keep)


def restorable_phantoms(porcelain: str, kept: Iterable[str]) -> tuple[str, ...]:
    """The phantoms `real_changes` dropped that `git checkout -- <path>` loses nothing on.

    Only a ` M` line qualifies: the index matches HEAD and the working file differs from
    it in bytes git's own filters erase, so restoring it from the index rewrites the line
    endings and nothing else. A staged phantom (`MM`, `M `) is left alone, because the
    index is then the one copy of something.

    `merge --ff-only` refuses over these exactly as over a real edit -- "Your local
    changes to the following files would be overwritten by merge" -- so a checkout this
    file calls clean was one the scheduled reconcile failed to sync on every run, ten in
    a row on ibkr_trader, whose nightly job rewrote `tickers.txt` with CRLF endings.
    """
    kept_set = set(kept)
    lines = [line for line in porcelain.splitlines() if line.startswith(" M ")]
    return tuple(path for path in parse_porcelain("\n".join(lines)) if path not in kept_set)


def parse_worktree_branches(text: str) -> tuple[str, ...]:
    """Branch names held by the repo's worktrees, from `git worktree list --porcelain`.

    Detached worktrees emit `detached` instead of a `branch` line and are simply
    absent from the result -- they hold no branch, so they block no delete.
    """
    prefix = "branch refs/heads/"
    return tuple(
        line[len(prefix) :].strip()
        for line in text.splitlines()
        if line.startswith(prefix) and line[len(prefix) :].strip()
    )


def parse_branch_upstreams(text: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """`(every local branch, those ahead of their upstream)`, from one `for-each-ref`.

    Reads `%(refname:short)<TAB>%(upstream:track)`. A tab is not a legal character
    in a ref name, so nothing on the left of the split can be part of a branch.

    `%(upstream:track)` is git's own answer to the question `branch -d` asks, which
    is why it is read instead of the ahead/behind counts against the *base* branch:

    - empty, or `[behind N]` -- the branch is an ancestor of its upstream, so `-d`
      takes it. Empty also covers a branch with no upstream configured at all.
    - `[gone]` -- the upstream is configured but its ref no longer resolves (the
      shape a merged-and-deleted PR branch leaves), so `-d` falls back to HEAD.
    - `[ahead N]`, with or without a `behind` -- the branch carries commits the
      upstream does not have, and `-d` refuses regardless of the base branch.
    """
    names: list[str] = []
    ahead: list[str] = []
    for line in text.splitlines():
        name, _, track = line.partition("\t")
        name = name.strip()
        if not name:
            continue
        names.append(name)
        if "ahead" in track:
            ahead.append(name)
    return tuple(names), tuple(ahead)


def parse_ahead_behind(text: str) -> tuple[int, int]:
    """(behind, ahead) from `rev-list --left-right --count base...HEAD`; (0, 0) if unparseable."""
    parts = text.split()
    if len(parts) != 2:
        return 0, 0
    try:
        return int(parts[0]), int(parts[1])
    except ValueError:
        return 0, 0


def is_task_branch(branch: str) -> bool:
    """True for a task branch whose lifecycle devkit is allowed to manage.

    Everything else is a *home* branch: the default branch, or a long-lived
    worktree anchor like `carameli-b`. The distinction is the whole basis of the
    branch axis below, so it is one predicate rather than a repeated startswith.
    """
    return tb.is_managed_task_branch(branch)


def is_retired(state: State) -> bool:
    """True for work sitting on a task branch that can never be committed to again.

    The shape a merged PR leaves behind: the branch was pushed, GitHub deleted it on
    merge, and `git fetch --prune` dropped the remote-tracking ref -- so the upstream
    is still configured but no longer resolves. `git_policy.evaluate_pre_commit`
    permanently retires exactly this branch, so *every* commit to it is refused.

    That makes work on it stranded in the same way work on a home branch is stranded:
    the branch underneath it is wrong, and the fix is a fresh one. The difference is
    only how it got there, which is why `--branch` handles both.

    Work is required. A retired branch with nothing on it is merely `spent`, and
    `--sync` deletes it -- cutting a branch to preserve nothing would leave a second
    dead branch behind.

    Two signals, because the cheap one is only a convention. `upstream_gone` reads the
    `branch.<name>.remote` entry git happens to leave behind, and anything that rewrites
    branch config clears it: an explicit `--unset-upstream`, a re-`checkout -b` over the
    same name, a worktree re-point. devkit hit that -- PR #22 merged, config entry empty,
    so the checkout read as READY and `--ship` planned a commit `git_policy` rejects on
    every run, reporting "git refused, the state needs a human" for a state that is
    entirely mechanical. `pr_merged` is the same question asked of the same authority the
    *hook* consults, which is what stops classification and enforcement disagreeing.
    """
    retired = state.upstream_gone or state.pr_merged
    return is_task_branch(state.branch) and retired and bool(state.dirty or state.ahead)


def is_merged_side_branch(state: State) -> bool:
    """True for a primary checkout left on a hand-named branch whose PR has merged.

    `is_task_branch` splits branches into managed task branches and *home* branches,
    and a home branch is where a checkout parks. A branch a person or a session cut
    by hand -- `remove-dell-idle-blank` -- is neither: it is not an `agent/` branch, so
    it read as home, and once its PR squash-merged it carried one commit `main` lacks
    by sha. That classified as `needs-branch`, which `--sync` never acts on, and
    `home_ref` named the dead branch itself as home: host-scripts' static checkout sat
    there for two weeks, 22 commits behind, with its scheduled tasks running the stale
    scripts.

    Only the primary checkout: a linked worktree's non-task branch is its anchor, which
    is home by design and has no default branch to fall back to. Only a clean tree with
    nothing unpushed, and only on GitHub's word that the PR merged -- the branch itself
    is never deleted here (`_reap_steps` reaps task branches alone), so moving the
    checkout home loses nothing even if the branch carried more than merged.
    """
    return (
        not state.linked
        and not state.anchor
        and bool(state.branch and state.default_branch)
        and state.branch != state.default_branch
        and not is_task_branch(state.branch)
        and state.pr_merged
        and not state.dirty
        and state.unpushed <= 0
    )


def home_ref(state: State) -> str:
    """The branch this worktree parks on between tasks; "" when it cannot be resolved.

    In order: the recorded anchor; the current branch if it is already a home
    branch; the default branch for a primary worktree; and for a linked worktree
    with none of those, a local branch named after the checkout directory. The
    last fallback is what lets a never-before-synced worktree find its way home
    (`carameli-b` the directory -> `carameli-b` the branch) without guessing at a
    branch that does not exist.

    A linked worktree cannot fall back to the default branch the way a primary can
    -- the primary already has it checked out and git permits only one holder --
    so exhausting the list returns "" and `sync_plan` refuses rather than guesses.
    """
    if state.anchor:
        return state.anchor
    if state.branch and not is_task_branch(state.branch) and not is_merged_side_branch(state):
        return state.branch
    if not state.linked:
        return state.default_branch
    return state.name if state.name in state.local_branches else ""


def classify_home(state: State) -> tuple[str, str]:
    """`classify`'s verdict for a checkout on any branch that is not a task branch.

    Untracked files alone do not hold it: a fast-forward leaves them where they are, and
    git refuses one that would overwrite any. sports_betting's `main` sat 4 commits behind
    over a stray `.env.bak-20261210` (12900339), which `fix_drift.dirty_default` had
    already ruled no drift, so nothing was ever going to move it."""
    if is_merged_side_branch(state):
        # Before the home-branch arm, which would read the merged commit as work
        # committed straight to a home branch and hold the checkout there.
        return SPENT, (
            f"on {state.branch}, whose PR merged -- the checkout returns to "
            f"{state.default_branch}; the branch is kept"
        )
    # An anchor is not the default branch, so say which branch is affected --
    # "on carameli-b" and "on main" need different fixes from the reader.
    where = state.branch
    if state.branch != state.default_branch:
        where += f" (not a {tb.BRANCH_PREFIX} task branch)"
    if state.dirty and state.ahead:
        return NEEDS_BRANCH, (
            f"{state.dirty} uncommitted file(s) and {state.ahead} unpushed commit(s) on {where}"
        )
    if state.dirty > state.untracked:
        return NEEDS_BRANCH, f"{state.dirty} uncommitted file(s) on {where}"
    if state.ahead:
        return NEEDS_BRANCH, f"{state.ahead} commit(s) committed straight to {where}, unpushed"
    left = f"; {state.untracked} untracked file(s) left as they are" if state.untracked else ""
    if state.behind:
        return NEEDS_PULL, f"{state.behind} commit(s) behind origin/{state.default_branch}{left}"
    return CLEAN, f"up to date{left}"


def classify(state: State) -> tuple[str, str]:
    """(verdict, reason) for one checkout. Total: every state gets exactly one verdict.

    The branch axis is what matters, and it splits on `is_task_branch`, not on
    "is this the default branch". Work on *any* home branch is stranded: `/ship`
    would happily open a PR from a long-lived worktree anchor like `carameli-b`
    (ship.py's `is_shippable` only refuses the default branch), which quietly
    turns a permanent worktree branch into a one-off PR branch. Both cases need
    the same fix -- a task branch cut underneath the work -- so both get
    `needs-branch` and `--branch` handles them identically.

    On a task branch, content means shippable and the only question is how far
    along it is. *No* content means the branch is spent -- merged, or cut and
    never used -- which is `spent-branch` rather than `clean` because the worktree
    is still parked on it and `--sync` has something to do.
    """
    if not state.is_git:
        return SKIPPED, "not a git checkout"
    if not state.default_branch:
        return BLOCKED, "cannot resolve origin/HEAD -- no base branch to ship against"
    if not state.branch:
        return BLOCKED, "detached HEAD -- check out a branch before shipping"
    if state.host == "none":
        return BLOCKED, "no origin remote -- nowhere to push"

    if not is_task_branch(state.branch):
        return classify_home(state)

    # Task branch.
    # Checked before `dirty`, and that order is the whole fix: a retired branch with
    # uncommitted work otherwise reads as READY, and `--ship` plans a commit the
    # branch policy rejects every single time. The sweep then reports "git refused,
    # the state needs a human" for a state it could have resolved itself.
    if is_retired(state):
        carried = []
        if state.dirty:
            carried.append(f"{state.dirty} uncommitted file(s)")
        if state.ahead:
            carried.append(f"{state.ahead} unmerged commit(s)")
        # Name the signal that actually fired. "Its remote branch is gone" is a lie on
        # the `pr_merged` path -- there the config entry never survived to go missing --
        # and a reason that misdescribes the state sends the reader looking for the
        # wrong thing.
        why = "whose PR merged" if state.pr_merged else "whose remote branch is gone"
        return NEEDS_REBRANCH, (
            f"{' and '.join(carried)} on {state.branch}, {why} "
            f"-- the branch is retired and cannot be committed to"
        )
    if state.dirty:
        return READY, f"{state.dirty} uncommitted file(s) on a task branch"
    if state.ahead == 0:
        # Nothing beyond the base: merged and spent, or cut and never used. Either
        # way the worktree should not still be sitting here.
        return SPENT, f"no commits beyond {state.default_branch} -- branch is spent"
    if not state.upstream:
        return READY, f"{state.ahead} commit(s), never pushed"
    if state.unpushed > 0:
        return READY, f"{state.unpushed} commit(s) not yet pushed to {state.upstream}"
    if state.pr_open:
        # Everything is on the remote and a PR is open for it, so the checkout is not
        # holding the work -- it is merely standing on the branch. That is a *sync*, not
        # a ship, and saying so is the whole point of this verdict: `needs-pr` is not in
        # SYNCABLE and nothing in the sweep ever confirms the PR, so a checkout left here
        # reported "confirm a PR is open" forever while its home branch stopped advancing.
        return (
            PARKED,
            f"{state.ahead} commit(s) pushed to {state.upstream}, PR open -- sync it home",
        )
    return NEEDS_PR, f"{state.ahead} commit(s) pushed to {state.upstream} -- confirm a PR is open"


def plan_for(state: State, verdict: str) -> list[str]:
    """Ordered next actions for a verdict. Non-empty for every non-terminal verdict.

    This list is the "nothing stranded" contract: if a repo is actionable, the
    sweep says concretely what unblocks it rather than leaving the reader to
    work it out from the state columns.
    """
    if verdict in TERMINAL:
        return []
    if verdict == BLOCKED:
        return ["inspect by hand -- the sweep will not guess at this state"]
    if verdict == NEEDS_PULL:
        # On the default branch this is a plain pull; on an anchor there is nothing
        # to pull *from* (its upstream is not origin/<default>), so it fast-forwards
        # onto the default branch instead. Both are what `--sync` emits.
        if state.branch == state.default_branch:
            return [f"git -C {state.name} pull --ff-only", "or: sweep.py --sync --yes"]
        return [
            f"git -C {state.name} merge --ff-only origin/{state.default_branch}",
            "or: sweep.py --sync --yes",
        ]
    if verdict == NEEDS_REBRANCH:
        return [
            f"cut a fresh {tb.BRANCH_PREFIX}... branch under the work -- {state.branch} "
            f"is retired (its remote branch is gone), so git refuses every commit to it "
            f"-- sweep.py --branch --yes",
            "then: /ship -- or sweep.py --ship --yes",
        ]
    if verdict in (SPENT, PARKED):
        home = home_ref(state)
        if not home:
            return [
                f"cannot resolve a home branch for the linked worktree {state.name} -- "
                f"check out its anchor branch by hand, then sweep.py --sync"
            ]
        home_steps = [
            f"git -C {state.name} checkout {home} && git merge --ff-only "
            f"origin/{state.default_branch}",
        ]
        if verdict == SPENT and not is_task_branch(state.branch):
            home_steps.append(f"({state.branch} stays -- the sweep deletes task branches only)")
        elif verdict == SPENT:
            home_steps.append(f"git -C {state.name} branch -d {state.branch} (spent)")
        else:
            # Deliberately not deleted: the PR is open, so the branch is still the one
            # under review. `sync_plan` scopes its reap to `verdict == SPENT` for the
            # same reason -- the checkout leaves the branch, the branch stays.
            home_steps.append(f"({state.branch} stays -- its PR is still open)")
        home_steps.append("or: sweep.py --sync --yes")
        return home_steps

    steps: list[str] = []
    if verdict == NEEDS_BRANCH:
        # task_branch owns the naming so a swept branch is indistinguishable from
        # one `worktree.py` cut for a box.
        steps.append(
            f"cut a {tb.BRANCH_PREFIX}... branch off HEAD (task_branch.branch_name) "
            f"so the work leaves {state.branch} -- sweep.py --branch --yes"
        )
    if state.behind:
        # Rebase pre-PR, merge post-PR: rebasing a branch with an open PR detaches
        # its review threads.
        rewrite = "merge" if verdict == NEEDS_PR else "rebase"
        steps.append(
            f"git fetch && git {rewrite} origin/{state.default_branch} "
            f"({state.behind} behind; conflict -> stop and report, never auto-resolve)"
        )
    if verdict == NEEDS_PR:
        steps.append("confirm an open PR exists for this branch; open one if not")
    else:
        steps.append("/ship -- review the diff, commit, push, open the PR")
    return steps


# --- mutation plans ---------------------------------------------------------
# Both are pure: they turn a State into git argv and nothing else, so every
# destructive-looking step is asserted in a test without a repo on disk.


def branch_plan(state: State, slug: str = "sweep", today: _dt.date | None = None) -> Plan:
    """`--branch`: get stranded work onto an `agent/...` branch it can be shipped from.

    The new branch is cut from HEAD, not from `origin/<default>`, so a dirty tree
    comes along untouched (`tb.checkout_base` makes the same call for the same
    reason: resetting onto the base could clobber uncommitted work).

    When the home branch carried commits, it is reset to `origin/<default>` here
    and only here. This is the one moment that is provably safe -- the task branch
    was just cut from that exact HEAD, so the commits have a second home before
    the first one moves. Leaving it would strand the home branch permanently
    diverged: once the PR merges as a squash or a merge commit, those commits are
    not ancestors of `origin/<default>` and `--sync`'s fast-forward can never
    succeed again.

    A *retired* task branch (`is_retired`) is the second way in, and it differs on
    both counts. Nothing is reset: the branch is already merged, so `--sync` reaps
    it, and forcing it would be rewriting a ref the sweep does not own. Nothing is
    anchored either -- the branch it came from is a task branch, and recording that
    as the worktree's home would send `--sync` to park on a dead branch. The topic
    is taken from the branch name instead of the slug, so the new branch reads as
    the continuation it is rather than as an unrelated `agent/sweep-<mmdd>`.
    """
    retired = is_retired(state)
    if is_task_branch(state.branch) and not retired:
        return Plan(refusal=f"already on a task branch ({state.branch})")
    if not state.branch or not state.default_branch:
        return Plan(refusal="no branch to cut from -- resolve the blocked state first")

    # The retired branch was named when the work started, from the task's own prompt.
    # That is a better topic than any slug one workspace-wide sweep could supply.
    topic = branch_topic(state.branch) if retired else ""
    name = tb.branch_name(tb.slugify(topic or slug), set(state.local_branches), today)
    steps: list[tuple[str, ...]] = [("checkout", "-b", name)]
    if state.ahead and not retired:
        steps.append(("branch", "-f", state.branch, f"origin/{state.default_branch}"))
    # Remember where the work came from so `--sync` can put the worktree back.
    return Plan(steps=tuple(steps), anchor="" if retired else state.branch)


def branch_topic(branch: str) -> str:
    """What a managed task branch is about: `codex/voicemail-0802` -> `voicemail`.

    Strips the prefix and the `-<mmdd>` stamp `tb.branch_name` adds, plus any `-N`
    disambiguator. Returns "" for anything that is not a task branch.
    """
    if not is_task_branch(branch):
        return ""
    prefix = tb.managed_branch_prefix(branch)
    return _DATE_SUFFIX_RE.sub("", branch[len(prefix) :])


def commit_message(state: State) -> str:
    """The subject line for a swept commit.

    Deliberately mechanical and deliberately not a description. Nothing here has
    read the diff, so a subject claiming to summarise it would be a fabrication --
    the honest thing is to say what the commit *is*: work that was stranded, and
    is now parked somewhere it can be reviewed.

    The scope comes from the *branch*, not from a caller-supplied slug. The branch
    was named when the work started -- by `worktree.py`, from the slug `task_slug.py`
    recorded for that prompt -- so it carries real intent from the moment there was
    some. A slug
    passed at sweep time cannot: one sweep spans every checkout in the workspace,
    so a single slug would stamp the same claimed topic onto unrelated repos.
    """
    topic = branch_topic(state.branch)
    # `sweep` is `--branch`'s own default, meaning "no topic was given" rather than
    # a topic that happens to be called sweep. Repeating it as a scope adds nothing.
    scope = f"({topic})" if topic and topic != "sweep" else ""
    return f"sweep{scope}: park stranded work ({state.dirty} file(s))"


def pr_body(state: State, limit: int = PR_BODY_FILE_LIMIT) -> str:
    """The body for a swept PR: where the work came from, and what is in it.

    The provenance line is the part worth writing down. Six months on, a PR
    full of unrelated files is a mystery unless it says it was swept off a home
    branch rather than authored as one change.
    """
    home = home_ref(state) or state.branch
    lines = [
        f"Opened automatically by `sweep.py --ship`. The work was sitting "
        f"uncommitted on `{home}`, where it could not be shipped from, and was "
        f"parked on `{state.branch}` so it is not lost.",
        "",
        "**Nothing has reviewed this.** No diff was read, so the title describes "
        "the sweep rather than the change. Retitle, split, or close it once you "
        "have looked.",
    ]
    if state.dirty_files:
        shown = state.dirty_files[:limit]
        lines += ["", f"Changed paths ({state.dirty}):", ""]
        lines += [f"- `{path}`" for path in shown]
        if len(state.dirty_files) > len(shown):
            lines.append(f"- …and {len(state.dirty_files) - len(shown)} more")
    return "\n".join(lines)


def ship_plan(state: State, verdict: str, *, labels: tuple[str, ...] = ()) -> Plan:
    """`--ship`: commit whatever is on a task branch, push it, and open its PR.

    The mode that exists because the previous split -- branch here, commit and PR
    by hand per repo -- left a workspace half-swept whenever attention moved on.
    What it gives up is real and is stated in every artifact it creates: no diff
    was read, so the commit subject and PR title describe the sweep rather than
    the change, and the PR body says so in as many words.

    Refuses anything not already on a task branch. `--branch` is what moves work
    there, and doing it implicitly here would mean one `--yes` could take work
    from an untouched home branch all the way to a published PR.

    Hooks are not bypassed: no `--no-verify`, no `--force`. A pre-commit gate that
    rejects the tree stops that checkout with its failure reported, which is the
    correct outcome -- the sweep publishes work, it does not launder it past the
    project's own checks.
    """
    if verdict == SKIPPED:
        return Plan()
    if verdict == BLOCKED:
        return Plan(refusal="blocked -- inspect by hand")
    if verdict == NEEDS_REBRANCH:
        # Distinct from the message below: this checkout *is* on a task branch, and
        # saying otherwise sends the reader looking for the wrong problem.
        return Plan(
            refusal=(
                f"{state.branch} is retired (its remote branch is gone) and cannot be "
                f"committed to -- run --branch first to cut a fresh branch under the work"
            )
        )
    if verdict not in SHIPPABLE:
        return Plan(
            refusal=(
                f"{verdict} -- nothing on a task branch to ship"
                + (" (run --branch first)" if verdict in BRANCHABLE else "")
            )
        )
    # Defensive: SHIPPABLE is only reachable from a task branch, and a plan that
    # pushed a home branch to a PR would be the one unrecoverable mistake here.
    if not is_task_branch(state.branch):
        return Plan(refusal=f"{state.branch} is not a {tb.BRANCH_PREFIX} task branch")

    steps: list[tuple[str, ...]] = []
    if state.dirty:
        # `-A` respects .gitignore, so this stages what the project already
        # considers its own -- but it is still everything, which is exactly the
        # bargain of an unattended sweep and why the PR says so.
        steps.append(("add", "-A"))
        steps.append(("commit", "-m", commit_message(state)))
    # Push when there is anything the remote has not got: uncommitted work we are
    # about to commit, commits never pushed (unpushed < 0 means no upstream), or
    # commits ahead of the upstream. `-u` sets the upstream the first time.
    if state.dirty or state.unpushed != 0:
        steps.append(("push", "-u", "origin", state.branch))
    return Plan(
        steps=tuple(steps),
        pr_title=commit_message(state),
        pr_body=pr_body(state),
        pr_head=state.branch,
        pr_base=state.default_branch,
        pr_labels=labels,
    )


def sync_plan(state: State, verdict: str, fetch: bool = True) -> Plan:
    """`--sync`: park a checkout on its home branch, current, with the spent branches gone.

    Refuses outright on anything holding unshipped work -- that is what makes `--sync`
    safe to run over the whole workspace while some repos are mid-flight.

    "Unshipped" is the test, and it is not the same as "no PR in flight". A `parked`
    checkout has an open PR and is still synced: every commit is on the remote, the tree
    is clean, and the branch itself survives (the reap below is scoped to `SPENT`), so
    what the checkout loses is its position and nothing else. Treating an open PR as a
    hold was the older reading, and its cost was a checkout that could never come home:
    `needs-pr` is not syncable, nothing in the sweep ever confirmed the PR, and the
    verdict therefore had no exit. A workspace checkout was found parked that way on
    another session's task branch, its home branch frozen days behind, reported as
    stranded at every session start with no action that would clear it.

    The reap is `branch -d`, never `-D`, and a branch whose upstream would make
    `-d` refuse gets that upstream unset first rather than the refusal forced --
    the comment on the loop below is where that decision lives.
    """
    if verdict == SKIPPED:
        return Plan()
    if verdict == BLOCKED:
        return Plan(refusal="blocked -- inspect by hand")
    if verdict not in SYNCABLE:
        return Plan(refusal=f"{verdict} -- unshipped work here; /ship it before syncing")

    home = home_ref(state)
    if not home:
        return Plan(
            refusal=(
                f"cannot resolve a home branch: {state.name} is a linked worktree on a "
                f"task branch with no recorded anchor and no local branch named "
                f"{state.name}. Check out its anchor by hand once and re-run."
            )
        )

    steps: list[tuple[str, ...]] = []
    if fetch:
        steps.append(("fetch", "--prune", "origin"))
    if state.phantom_files:
        # Before the checkout and the merge, either of which git refuses over them --
        # see `restorable_phantoms` for why this discards nothing.
        steps.append(("checkout", "--", *state.phantom_files))
    if state.branch != home:
        steps.append(("checkout", home))
    # Unconditional: `behind` was measured against the *old* HEAD, so after a
    # checkout it says nothing about where `home` sits. `--ff-only` makes an
    # already-current branch a no-op and a diverged one an error, never a merge.
    steps.append(("merge", "--ff-only", state.follows or f"origin/{state.default_branch}"))
    steps += _reap_steps(state, verdict, home)

    # Only linked worktrees need the record: a primary can always fall back to the
    # default branch, so storing it there would just be a value that can go stale.
    return Plan(steps=tuple(steps), anchor=home if state.linked else "")


def _reap_steps(state: State, verdict: str, home: str) -> list[tuple[str, ...]]:
    """`sync_plan`'s branch deletes, run once the checkout stands on `home`.

    Everything merged, plus the spent branch we are standing on (trivially
    merged, so `-d` takes it). Never `home` itself, and never `-D`: an unmerged
    branch surviving this is the correct outcome, not a failure to force past.

    Never a branch a *sibling* worktree is on either. Reaping is repo-wide while
    a checkout is per-worktree, so `carameli-b` sees the branch `carameli` is
    working on, merged into origin/master, and reads it as abandoned. Git would
    refuse the delete, but a plan that proposes it is a plan that reports a
    failure on a healthy workspace -- and the dry run stops being trustworthy.
    """
    steps: list[tuple[str, ...]] = []
    live_elsewhere = {b for b in state.worktree_branches if b != state.branch}
    doomed: list[str] = []
    for candidate in (*state.merged_task_branches, state.branch if verdict == SPENT else ""):
        if not is_task_branch(candidate) or candidate in doomed:
            continue
        if candidate != home and candidate not in live_elsewhere:
            doomed.append(candidate)
    for branch in doomed:
        # `-d` consults the branch's *upstream* when it has one, and only falls back
        # to HEAD when it does not -- so a branch git itself listed as merged into
        # origin/<default> is still refused if it carries commits `origin/<branch>`
        # never got. Rebasing a task branch onto the base after its PR merged leaves
        # exactly that: the rebase comes up empty, the local branch lands on the base
        # tip, and the remote branch still holds the pre-rebase commits. Two of those
        # failed a sweep with "not fully merged" for work that was entirely merged.
        #
        # Unsetting first is what makes `-d` ask the question this mode is actually
        # about -- is the work in the base branch? -- instead of a question about
        # pushing. It is not a way around the refusal: `-d` still checks, now against
        # HEAD, which the preceding steps just fast-forwarded to origin/<default>. A
        # branch holding real work is refused exactly as before, which is why this is
        # an unset and not a `-D`. Nothing is lost either way: deleting a branch drops
        # its `branch.<name>.*` config anyway, so on the path that succeeds the unset
        # changes nothing at all.
        if branch in state.ahead_of_upstream:
            steps.append(("branch", "--unset-upstream", branch))
        steps.append(("branch", "-d", branch))
    return steps


def dedupe_branch_names(pairs: list[tuple[State, Plan]]) -> list[Plan]:
    """The plans, in order, with each new branch name claimed by one checkout only.

    `branch_plan` picks a free name by checking `state.local_branches`, which was
    read during `inspect()` -- before any plan ran. Two linked worktrees of one
    repo share a ref store, so they see the same branch list, and both pick the
    same name; the first `checkout -b` creates it and the second dies on `fatal: a
    branch named 'agent/sweep-0802' already exists`, leaving that worktree still
    stranded while the run reports success everywhere else.

    Same shape as `dedupe_reaps` and the same resolution: first claim wins,
    matching the order `run_mode` applies them in. The loser is bumped to the
    `-N` suffix `tb.branch_name` would have given it had it known.
    """
    claimed: dict[str, set[str]] = {}
    plans: list[Plan] = []
    for state, plan in pairs:
        # No key means git would not say; treat the checkout as its own store
        # rather than merging every unknown into one bucket.
        seen = claimed.setdefault(state.git_common_dir or f"?{state.name}", set())
        steps: list[tuple[str, ...]] = []
        for step in plan.steps:
            if step[:2] == ("checkout", "-b"):
                name = step[2]
                while name in seen:
                    name = _bump(name, seen)
                seen.add(name)
                step = ("checkout", "-b", name)
            steps.append(step)
        plans.append(replace(plan, steps=tuple(steps)))
    return plans


def _bump(name: str, taken: set[str]) -> str:
    """`name` with the next free `-N` suffix -- `tb.branch_name`'s convention."""
    n = 2
    while f"{name}-{n}" in taken:
        n += 1
    return f"{name}-{n}"


def dedupe_reaps(pairs: list[tuple[State, Plan]]) -> list[Plan]:
    """The plans, in order, with each `branch -d` claimed by exactly one checkout.

    `merged_task_branches` is repo-wide but a plan is per-worktree, so a branch
    that is merged and idle lands in the plan of *every* linked sibling sharing
    the ref store. The first to run deletes it and the rest fail on a branch that
    is already gone -- a healthy workspace reporting a failure, which is the same
    thing `live_elsewhere` exists to prevent one step earlier in `sync_plan`.

    First claim wins, matching the order `run_mode` applies them in. If that
    checkout's plan fails before reaching the delete, the branch survives to the
    next sweep -- a reap deferred, never a reap done to the wrong repo.
    """
    claimed: dict[str, set[str]] = {}
    plans: list[Plan] = []
    for state, plan in pairs:
        # No key means git would not say; treat the checkout as its own store
        # rather than merging every unknown into one bucket.
        seen = claimed.setdefault(state.git_common_dir or f"?{state.name}", set())
        steps: list[tuple[str, ...]] = []
        for step in plan.steps:
            if step[:2] == ("branch", "-d"):
                if step[2] in seen:
                    continue
                seen.add(step[2])
            # The unset that precedes a delete belongs to that delete's claim. Left
            # behind on its own it would run against a branch the winning sibling
            # has already deleted, and `--unset-upstream` on a branch that is gone
            # is fatal -- aborting the loser's plan before it has even parked. It
            # sits immediately before its own `-d`, so at this point the name is in
            # `seen` only when another checkout claimed it.
            elif step[:2] == ("branch", "--unset-upstream") and step[2] in seen:
                continue
            steps.append(step)
        plans.append(replace(plan, steps=tuple(steps)))
    return plans


def dedupe_note(results: list[Result]) -> dict[str, list[str]]:
    """Checkout names grouped by shared remote, for the >1 case only.

    `carameli`/`carameli-b` and `ibkr_trader`/`ibkr_trader-b` are separate
    checkouts of the same GitHub repo. Both can strand work independently, so
    both are swept -- but a reader counting open PRs needs to know two rows can
    land on one repo.
    """
    by_remote: dict[str, list[str]] = {}
    for result in results:
        url = result.state.remote_url
        if url:
            by_remote.setdefault(url, []).append(result.state.name)
    return {url: names for url, names in by_remote.items() if len(names) > 1}


def exit_code(results: list[Result]) -> int:
    """0 all clear, 1 something needs action, 2 something is blocked."""
    verdicts = {result.verdict for result in results}
    if BLOCKED in verdicts:
        return 2
    return 1 if verdicts & ACTIONABLE else 0


# --- git IO -----------------------------------------------------------------


def git_for(path: Path) -> Git:
    """A `git(*args)` callable bound to one checkout; `env=` replaces the environment, as
    a push that skips the pre-push gate needs (`release.push_env`)."""

    def git(*args: str, env: Mapping[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        # Only what talks to the remote is bounded: a push runs the pre-push gate.
        return run_bounded(
            ["git", "-C", str(path), *args],
            NETWORK_TIMEOUT if args and args[0] in NETWORK_VERBS else None,
            env=None if env is None else dict(env),
        )

    return git


def _out(result: subprocess.CompletedProcess[str]) -> str:
    return result.stdout.strip() if result.returncode == 0 else ""


def has_origin(path: Path) -> bool:
    """Whether the checkout at `path` has an `origin` remote to push to and gate on.

    A project generated with `new-project.py --no-remote` (d2r_relay) has none, by its
    owner's choice: no PR can be opened for it, no gate read off it, and no box cut
    off `origin/HEAD`. `gate_evidence.published` and `upgrade-project.candidates_for`
    both ask this one question."""
    return bool(_out(git_for(path)("remote", "get-url", "origin")))


def common_dir(git: Git, path: Path) -> str:
    """Absolute path to the ref store this checkout deletes branches from.

    The identity that matters for reaping. `--git-common-dir` answers `.git` for a
    primary worktree and the *primary's* git dir for a linked one, so linked
    siblings collapse to one key while two clones of the same remote stay
    distinct -- which is the whole point, since separate clones each hold their
    own copy of a merged branch and must each reap it.
    """
    raw = _out(git("rev-parse", "--git-common-dir"))
    if not raw:
        return ""
    # Relative for a primary, absolute for a linked worktree; `/` handles both.
    return str((path / raw).resolve())


def anchor_path(git: Git, path: Path) -> Path | None:
    """Where this worktree's anchor marker lives, or None if git will not say.

    `rev-parse --git-path` resolves to the *worktree's* git dir
    (`.git/worktrees/<name>/`) for a linked checkout and to `.git/` for a primary,
    which is exactly the per-worktree scoping the marker needs. The returned path
    is relative to the repo, and we run git with `-C path`, so join it back onto
    `path` when it is not absolute.
    """
    raw = _out(git("rev-parse", "--git-path", ANCHOR_MARKER_NAME))
    if not raw:
        return None
    marker = Path(raw)
    return marker if marker.is_absolute() else path / marker


def read_anchor(git: Git, path: Path) -> str:
    """The recorded home branch for this worktree; "" when unset or unreadable."""
    marker = anchor_path(git, path)
    if marker is None or not marker.is_file():
        return ""
    try:
        return marker.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def write_anchor(git: Git, path: Path, branch: str) -> None:
    """Record `branch` as this worktree's home. Best-effort: a failure to write
    only costs the dirname fallback in `home_ref`, never correctness."""
    marker = anchor_path(git, path)
    if marker is None:
        return
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(f"{branch}\n", encoding="utf-8")
    except OSError:
        pass


def merged_task_branches(git: Git, default_branch: str) -> tuple[str, ...]:
    """The local task branches already merged into `origin/<default_branch>`: what
    `--sync` reaps. Empty when there is no default branch to measure against."""
    if not default_branch:
        return ()
    listed = _out(
        git("branch", "--merged", f"origin/{default_branch}", "--format=%(refname:short)")
    )
    return tuple(line for line in listed.splitlines() if is_task_branch(line))


def wants_merged_probe(state: State) -> bool:
    """True when GitHub's "did this branch's PR merge" would change `state`'s verdict.

    Gated hard, because the probe is a network round trip per checkout and a ten-repo
    sweep runs it serially. Two states, each the only one its reader decides on:

    - a task branch with no upstream and no surviving config entry, carrying work --
      `is_retired`, since the config entry is a convention, not a guarantee;
    - a primary checkout on a hand-named branch, clean, nothing unpushed --
      `is_merged_side_branch`. A primary normally stands on its default branch, so
      this costs an ordinary sweep nothing.
    """
    if is_task_branch(state.branch):
        return not state.upstream and not state.upstream_gone and bool(state.dirty or state.ahead)
    return is_merged_side_branch(replace(state, pr_merged=True))


def has_merged_pr(gh: Git, branch: str) -> bool:
    """True when GitHub reports a merged PR for `branch`. Same query `git_policy` runs.

    Fails **open** on every error path -- a non-zero `gh`, unparseable JSON, an
    unexpected shape, and `gh` not being installed at all. The asymmetry is deliberate:
    missing a retirement costs nothing new (git still refuses the commit and names the
    reason, which is today's behaviour), while inventing one would send `--branch` to
    cut a branch under work that did not need it, on the say-so of an offline or
    unauthenticated `gh`.

    "Every error path" has to include the one where the callable *raises*.
    `gh_for` is a bare `subprocess.run`, so a machine with no `gh` on PATH gets a
    `FileNotFoundError` out of the middle of `inspect()` -- a traceback, in the tool
    whose entire contract is that it reports rather than guesses. Nothing caught it
    because every other caller reads a returncode.
    """
    try:
        result = gh(
            "pr", "list", "--head", branch, "--state", "merged", "--limit", "1", "--json", "number"
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if result.returncode != 0:
        return False
    try:
        payload = json.loads(result.stdout or "[]")
    except json.JSONDecodeError:
        return False
    return isinstance(payload, list) and bool(payload)


def has_open_pr(gh: Git, branch: str) -> bool:
    """True when GitHub reports an *open* PR for `branch`.

    Fails **closed** on every error path, which is the opposite of `has_merged_pr`
    directly above, and the asymmetry follows from what each answer is used for. A
    missed merge costs nothing new: git still refuses the commit and says why. A missed
    *open* PR costs nothing new either -- the verdict stays `needs-pr`, exactly today's
    behaviour. But a wrongly *asserted* open PR would send `--sync` to move a checkout
    off the branch it is standing on, on the say-so of an offline or unauthenticated
    `gh`. So the direction of the safe default is set by which mode consumes it, not by
    a house style: this one feeds SYNCABLE and the one above feeds `--branch`.

    Same catch set as `has_merged_pr`, and for the same reason -- `gh_for` is a bare
    `subprocess.run`, so a machine with no `gh` on PATH raises rather than returning a
    code, out of the middle of a function whose contract is to report and not to guess.
    """
    try:
        result = gh(
            "pr", "list", "--head", branch, "--state", "open", "--limit", "1", "--json", "number"
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if result.returncode != 0:
        return False
    try:
        payload = json.loads(result.stdout or "[]")
    except json.JSONDecodeError:
        return False
    return isinstance(payload, list) and bool(payload)


def _dirty_files(git: Git, porcelain: str) -> tuple[str, ...]:
    """`porcelain`'s paths that hold work, for `inspect`.

    Only asks git for a diff when status claims there is one -- and only trusts the
    answer when the call succeeded, so a checkout with no HEAD keeps every path. See
    `real_changes` for what the two commands disagree about and what that cost.
    """
    dirty_files = parse_porcelain(porcelain)
    if dirty_files:
        diff = git("diff", "--name-only", "HEAD")
        if diff.returncode == 0:
            dirty_files = real_changes(porcelain, (diff.stdout or "").splitlines())
    return dirty_files


def follows(path: Path, git: Git) -> str:
    """`origin/green` for devkit's own checkout once that ref exists, else "".

    That checkout is the code the pass runs, and `fix-pass-watchdog.update_target` holds it
    on the newest commit whose gate passed, so a bad merge cannot break the pass that
    repairs it. This job syncs every checkout, so taking this one to the tip would undo
    that every fifteen minutes. A project's checkout is only what a person reads.

    Recognised by `DEVKIT_ONLY`, the watchdog that does the holding, which no consumer
    carries. The marker was once `scripts/devkit_manifest.py`, which is vendored, so every
    project's checkout was held on its own `green` too -- and host-scripts', never moved
    past its first commit, hid the `[schedule]` claims merged on `main` from
    `project_tasks.declared`, which filed its tasks as unowned again every pass.
    """
    if not (path / DEVKIT_ONLY).is_file():
        return ""
    known = git("rev-parse", "--verify", "--quiet", "refs/remotes/origin/green")
    return "origin/green" if known.returncode == 0 else ""


def read_upstream(git: Git, branch: str) -> tuple[str, int, bool]:
    """The branch's upstream, its unpushed commits (-1 unknown), and whether it is gone."""
    upstream = _out(git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"))
    unpushed = -1
    if upstream:
        raw = _out(git("rev-list", "--count", "@{u}..HEAD"))
        unpushed = int(raw) if raw.isdigit() else -1
    # `@{u}` fails identically for "never pushed" and "pushed, then the remote branch
    # was deleted" -- and the second is what a merged PR leaves behind. Deleting the
    # remote branch does not clear `branch.<name>.remote`, so the surviving config
    # entry is what tells the two apart. Read only when `@{u}` came back empty: for a
    # live branch the question is already answered.
    gone = bool(branch and not upstream and _out(git("config", "--get", f"branch.{branch}.remote")))
    return upstream, unpushed, gone


def inspect(
    name: str,
    path: Path,
    git: Git | None = None,
    gh: Git | None = None,
    fetch: bool = True,
) -> State:
    """Read one checkout's git state. `fetch=False` skips the network (stale counts)."""
    dot_git = path / ".git"
    if not dot_git.exists():
        return State(name=name, path=str(path), is_git=False)
    git = git or git_for(path)

    if fetch:
        git("fetch", "--quiet", "origin")

    remote_url = _out(git("remote", "get-url", "origin"))
    default_branch = tb.detect_default_branch(git, fallback="")
    branch = _out(git("branch", "--show-current"))
    porcelain = git("status", "--porcelain").stdout or ""
    dirty_files = _dirty_files(git, porcelain)

    behind = ahead = 0
    if default_branch:
        behind, ahead = parse_ahead_behind(
            _out(git("rev-list", "--left-right", "--count", f"origin/{default_branch}...HEAD"))
        )

    upstream, unpushed, upstream_gone = read_upstream(git, branch)
    anchor = read_anchor(git, path)
    pr_merged = fetch and wants_merged_probe(
        State(
            name=name,
            branch=branch,
            default_branch=default_branch,
            dirty=len(dirty_files),
            ahead=ahead,
            upstream=upstream,
            unpushed=unpushed,
            upstream_gone=upstream_gone,
            linked=dot_git.is_file(),
            anchor=anchor,
        )
    )
    if pr_merged:
        pr_merged = has_merged_pr(gh or gh_for(path), branch)
    # The mirror of the gate above, and just as tight: only for a task branch that is
    # fully pushed and clean -- the single state that would otherwise classify as
    # `needs-pr`. Every other state is decided without this answer, so asking would be a
    # network round trip per checkout that changes nothing. The two gates are mutually
    # exclusive by their `upstream` terms, so a sweep makes at most one `gh` call per
    # checkout, which is what it made before this existed.
    pr_open = False
    if (
        fetch
        and upstream
        and unpushed == 0
        and is_task_branch(branch)
        and ahead
        and not dirty_files
    ):
        pr_open = has_open_pr(gh or gh_for(path), branch)

    # One listing answers both questions -- which branches exist, and which of them
    # `branch -d` will refuse -- so the two can never disagree about a branch.
    local_branches, ahead_of_upstream = parse_branch_upstreams(
        _out(
            git(
                "for-each-ref",
                "--format=%(refname:short)%09%(upstream:track)",
                "refs/heads/",
            )
        )
    )
    merged = merged_task_branches(git, default_branch)

    return State(
        name=name,
        path=str(path),
        host=remote_host(remote_url),
        default_branch=default_branch,
        follows=follows(path, git),
        branch=branch,
        dirty=len(dirty_files),
        untracked=len(untracked_paths(porcelain)),
        dirty_files=dirty_files,
        phantom_dirty=len(parse_porcelain(porcelain)) - len(dirty_files),
        phantom_files=restorable_phantoms(porcelain, dirty_files),
        behind=behind,
        ahead=ahead,
        upstream=upstream,
        unpushed=unpushed,
        upstream_gone=upstream_gone,
        pr_merged=pr_merged,
        pr_open=pr_open,
        remote_url=remote_url,
        # A linked worktree's `.git` is a file pointing at the primary's git dir.
        linked=dot_git.is_file(),
        anchor=anchor,
        local_branches=local_branches,
        merged_task_branches=merged,
        ahead_of_upstream=ahead_of_upstream,
        worktree_branches=parse_worktree_branches(_out(git("worktree", "list", "--porcelain"))),
        git_common_dir=common_dir(git, path),
    )


# --- executing a plan -------------------------------------------------------


def gh_for(path: Path) -> Git:
    """A `gh(*args)` callable bound to one checkout.

    `gh` reads the repo from the working directory -- there is no `-C` -- so the
    binding is `cwd` rather than an argument.
    """

    def gh(*args: str) -> subprocess.CompletedProcess[str]:
        return run_bounded(["gh", *args], GH_TIMEOUT, cwd=str(path))

    return gh


# GitHub failing on its own side, or the network between: a server error, as `gh`
# (`HTTP 500`) or a push (`remote: Internal Server Error`) words it, a timeout, a dropped
# or refused connection. Asking again may answer it; a refusal -- a 4xx, a rejected
# ref -- is the same answer every time. bc1ec6d1 (a dispatch), a0287c8b and 4d942641
# (a ship's PR and push) each filed a minute's outage as a harness defect. A TLS handshake
# that broke off is the network's too: f1373302, Windows' schannel on a reconcile fetch
# that went through when run again minutes later. So is a connection GitHub closed with
# no answer, or dropped mid-read -- curl's 52 and 56: ce9a7cce, roguelike's reconcile
# fetch, never asked again because these words were missing here. GitHub also fails with
# no status at all: GraphQL's catch-all, and the ref store's own fatal on a push --
# 9c48bdc9 and 9cde3743, two carameli ships filed as defects, each through on the next pass.
# A 408 is the one 4xx that is GitHub timing out, not refusing: 78016688, data-lake's fetch.
# A rate limit is a refusal that lifts on its own within the hour, so the next pass is
# the retry that answers it: 8ce4c80f and 15f252b9, one ship's PR filed twice while the
# API quota was spent, which no fixer could change.
_TRANSIENT = re.compile(
    r"\bHTTP 5\d\d\b|\bHTTP 408\b|internal server error|bad gateway|service unavailable"
    r"|timeout|timed out|error connecting|connection (?:was )?reset|could not resolve host"
    r"|failed to receive handshake|SSL/TLS connection failed"
    r"|empty reply from server|recv failure"
    # curl 7, a connection that never opened: 8959f00a's push and 12a10e2f's and
    # 2a325343's reconcile fetches, two PCs in one five-minute outage, none asked again.
    r"|failed to connect to|could(?: not|n't) connect to server"
    r"|something went wrong while executing your query|fatal error in commit_refs"
    r"|rate limit (?:already )?exceeded|secondary rate limit",
    re.I,
)


def transient(said: str) -> bool:
    """Whether a `gh` or `git` call failed on GitHub's side or the network's, not on the
    request."""
    return bool(_TRANSIENT.search(said))


# `gh pr create`'s refusal for a head that already has an open PR, which names it.
PR_ALREADY_EXISTS = re.compile(
    r"a pull request for branch .* already exists:\s*(?P<url>https://\S+/pull/\d+)"
)


def ensure_pr(gh: Git, plan: Plan) -> tuple[str, bool, str]:
    """Open a PR for `plan.pr_head`, or find the one already open.

    Opened ready for review, not as a draft. A draft is a claim about *intent* --
    "not finished yet" -- and these are finished: the work is on the branch and the
    branch is pushed. What is unreviewed is the description, and the body says so in
    its own words rather than relying on a status flag to imply it. Drafts also
    suppress review requests and CODEOWNERS notifications, which is the opposite of
    useful for a PR nobody has looked at.

    Returns `(url, created, error)`. Reusing an existing PR is a success, not a
    conflict: `--ship` has to be safe to re-run over a workspace where some
    checkouts were shipped on an earlier pass, and `gh pr create` on a branch that
    already has one fails with a message that reads like a real error.

    A label failure is an error, not a shrug, and the URL is still returned beside
    it: the PR is real either way, but a plan that asked for `automerge` and did
    not get it is a PR that silently waits for the review it was labelled to skip.

    Only an **open** PR is reused (`open_pr_url`). `gh pr view <branch>` answers with
    the branch's newest PR in any state, so commits pushed after its PR merged were
    "shipped" to that merged PR and never reached the base (73f9d6a on
    `agent/fix-harness-ledger-1201-10`, after #945; ledger group 23b7e686).
    """
    if url := open_pr_url(gh, plan.pr_head):
        return url, False, _apply_labels(gh, plan, url)

    for label in plan.pr_labels:
        ensured = _ensure_label(gh, label)
        if ensured.returncode != 0:
            return "", False, (ensured.stderr or ensured.stdout or "").strip()

    label_args = [arg for label in plan.pr_labels for arg in ("--label", label)]
    created = gh(
        "pr",
        "create",
        "--base",
        plan.pr_base,
        "--head",
        plan.pr_head,
        "--title",
        plan.pr_title,
        "--body",
        plan.pr_body,
        *label_args,
    )
    if created.returncode != 0:
        return _reuse_named(gh, plan, (created.stderr or created.stdout or "").strip())
    # `gh pr create` prints the URL as its last line of output.
    lines = [line.strip() for line in created.stdout.splitlines() if line.strip()]
    return (lines[-1] if lines else ""), True, ""


def open_pr_url(gh: Git, head: str) -> str:
    """The URL of `head`'s open PR; "" when it has none or `gh` cannot say. A merged or
    closed PR is never it: a new commit on that branch needs a PR of its own."""
    listed = gh("pr", "list", "--head", head, "--state", "open", "--json", "url")
    if listed.returncode != 0:
        return ""
    try:
        rows = json.loads(listed.stdout or "[]")
    except ValueError:
        return ""
    urls = [str(r["url"]) for r in rows if isinstance(r, dict) and r.get("url")]
    return urls[0] if isinstance(rows, list) and urls else ""


def _reuse_named(gh: Git, plan: Plan, said: str) -> tuple[str, bool, str]:
    """`ensure_pr`'s answer to a refused `gh pr create`. The view before it can miss a PR
    GitHub already has -- one a moment old, or a view the network dropped -- and the
    refusal then names it (12b705c9): that is the PR the call was looking for, so it is
    reused like one the view found. Any other refusal is the error."""
    if found := PR_ALREADY_EXISTS.search(said):
        return found["url"], False, _apply_labels(gh, plan, found["url"])
    return "", False, said


def _ensure_label(gh: Git, label: str):
    """Create `label` in the repo, idempotently -- `--force` also makes an existing
    label converge on this spelling of its colour and description."""
    return gh(*_label_args(label))


def _label_args(label: str) -> tuple[str, ...]:
    color, description = LABEL_SPECS.get(label, ("ededed", ""))
    return ("label", "create", label, "--force", "--color", color, "--description", description)


# Seconds before each retry of an idempotent `gh` call that lost its connection, and the
# words that say it did: Go's `wsarecv`/`read tcp` on Windows, a reset or a timeout
# elsewhere. #482 already wore `automerge` when re-applying it dropped on 2026-10-01, and
# the ship was filed as failed while the PR went on to merge.
GH_RETRY_DELAYS = (2.0, 5.0)
GH_DROPPED = ("wsarecv", "read tcp", "connection", "timeout", "timed out", "eof", "tls handshake")


def _gh_retrying(gh: Git, *args: str):
    """`gh(*args)`, asked again after each delay while its failure is a dropped connection.
    Only for a call that is safe to repeat."""
    done = gh(*args)
    for delay in GH_RETRY_DELAYS:
        said = (done.stderr or done.stdout or "").lower()
        if done.returncode == 0 or not any(word in said for word in GH_DROPPED):
            break
        time.sleep(delay)
        done = gh(*args)
    return done


def _apply_labels(gh: Git, plan: Plan, url: str) -> str:
    """Add `plan.pr_labels` to an existing PR; "" on success, the failure otherwise."""
    for label in plan.pr_labels:
        ensured = _gh_retrying(gh, *_label_args(label))
        if ensured.returncode != 0:
            detail = (ensured.stderr or ensured.stdout or "").strip()
            return f"PR exists at {url}, but creating label `{label}` failed: {detail}"
        added = _gh_retrying(gh, "pr", "edit", plan.pr_head, "--add-label", label)
        if added.returncode != 0:
            detail = (added.stderr or added.stdout or "").strip()
            return f"PR exists at {url}, but labelling it `{label}` failed: {detail}"
    return ""


@dataclass
class Applied:
    """What running one checkout's plan actually did."""

    name: str
    plan: Plan
    ran: list[str] = field(default_factory=list)
    failed: str = ""
    error: str = ""
    pr_url: str = ""
    pr_created: bool = False

    @property
    def ok(self) -> bool:
        return not self.failed and not self.plan.refusal


# A step refused because another git process held or moved a ref under it. Git writes
# nothing when it cannot take the lock, so running the step once more is safe.
# 85ef9bc3: VS Code's `git pull --tags origin main` fast-forwarded ibkr_trader at
# 10:51:23 while reconcile's `merge --ff-only origin/main` was under way, and reconcile
# reported "git refused, the state needs a human" over a checkout already up to date.
REF_RACE = re.compile(
    r"cannot lock ref|is at [0-9a-f]+ but expected [0-9a-f]+|Unable to create '[^']*\.lock'",
    re.I,
)
REF_RACE_PAUSE = 2.0
# A step that failed on the network (`transient`) is asked again this many times,
# `NETWORK_PAUSE` apart, before it counts as failed. f1373302: the scheduled reconcile's
# `fetch` of ibkr_trader broke off in a TLS handshake, and the run said "git refused,
# which means the state needs a human" over a fetch that worked when run again.
NETWORK_RETRIES = 2
NETWORK_PAUSE = 15.0


def _said(completed: subprocess.CompletedProcess[str]) -> str:
    return f"{completed.stderr or ''}\n{completed.stdout or ''}"


def run_step(git: Git, step: tuple[str, ...], pause: Callable[[float], None] = time.sleep):
    """`git(*step)`, run once more after `REF_RACE_PAUSE` when another process raced it
    for a ref (`REF_RACE`), and up to `NETWORK_RETRIES` more after `NETWORK_PAUSE` when it
    failed on the network (`transient`)."""
    completed = git(*step)
    if completed.returncode != 0 and REF_RACE.search(_said(completed)):
        pause(REF_RACE_PAUSE)
        completed = git(*step)
    for _ in range(NETWORK_RETRIES):
        if completed.returncode == 0 or not transient(_said(completed)):
            break
        pause(NETWORK_PAUSE)
        completed = git(*step)
    return completed


# The steps that reap a branch. The other half of losing a race: a box reaper deleted the
# branch between `inspect` and the step, so the step finds nothing to act on.
BRANCH_REAP_STEPS = (("branch", "-d"), ("branch", "--unset-upstream"))


def branch_already_gone(git: Git, step: tuple[str, ...]) -> bool:
    """Whether `step` reaps a branch git now says does not exist.

    Asked of git rather than read off the error: `--unset-upstream` on a missing branch
    says "has no upstream information", the same words as on a branch that is there.
    3f2e8171: a box reaper deleted social-scraper's adoption branch mid-pass, and the
    sync's `branch -d` failed the scheduled reconcile over a branch already gone.
    """
    return (
        step[:2] in BRANCH_REAP_STEPS
        and git("rev-parse", "--verify", "--quiet", f"refs/heads/{step[2]}").returncode != 0
    )


def apply_plan(
    name: str,
    path: Path,
    plan: Plan,
    git: Git | None = None,
    gh: Git | None = None,
    pause: Callable[[float], None] = time.sleep,
) -> Applied:
    """Run a plan's steps in order, stopping at the first failure.

    Stopping matters: the steps are ordered so that a later one is only safe once
    the earlier ones succeeded (nothing is deleted before the checkout that moved
    off it), so continuing past a failure is how a safe plan turns unsafe. The PR
    is the last thing of all, for the same reason: a PR opened on a branch whose
    push failed points at a ref the remote does not have. A step that lost a race for a
    ref is run once more (`run_step`) before it counts as failed, and one that reaps a
    branch another process already deleted (`branch_already_gone`) counts as done.
    """
    result = Applied(name=name, plan=plan)
    if plan.refusal:
        return result
    git = git or git_for(path)
    for step in plan.steps:
        completed = run_step(git, step, pause)
        rendered = "git " + " ".join(step)
        if completed.returncode != 0 and branch_already_gone(git, step):
            result.ran.append(f"{rendered} -- the branch was already deleted")
            continue
        if completed.returncode != 0:
            result.failed = rendered
            result.error = (completed.stderr or completed.stdout or "").strip()
            return result
        result.ran.append(rendered)
    if plan.pr_title:
        url, created, error = ensure_pr(gh or gh_for(path), plan)
        if error:
            result.failed = "gh pr create"
            result.error = error
            return result
        result.pr_url = url
        result.pr_created = created
        result.ran.append(f"gh pr create ({'opened' if created else 'reused'}) {url}")
    if plan.anchor:
        write_anchor(git, path, plan.anchor)
    return result


def sweep(root: Path, names: list[str], fetch: bool = True) -> list[Result]:
    """Inspect and classify every named checkout under `root`."""
    results: list[Result] = []
    for name in names:
        state = inspect(name, root / name, fetch=fetch)
        verdict, reason = classify(state)
        results.append(Result(state, verdict, reason, plan_for(state, verdict)))
    return results


# --- reporting --------------------------------------------------------------


def _base_column(state: State) -> str:
    if not state.default_branch:
        return "?"
    return f"-{state.behind}/+{state.ahead}"


def render(results: list[Result]) -> str:
    """The human-readable report: one row per checkout, then the plans."""
    rows = [("PROJECT", "BRANCH", "DIRTY", "vs BASE", "VERDICT")]
    for result in results:
        state = result.state
        rows.append(
            (
                state.name,
                state.branch or ("-" if state.is_git else "n/a"),
                str(state.dirty) if state.is_git else "-",
                _base_column(state) if state.is_git else "-",
                result.verdict,
            )
        )
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    lines = [
        "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip() for row in rows
    ]
    lines.insert(1, "  ".join("-" * w for w in widths))

    actionable = [r for r in results if r.verdict in ACTIONABLE]
    if actionable:
        lines.append("")
        lines.append(f"{len(actionable)} checkout(s) need action:")
        for result in actionable:
            lines.append(f"\n  {result.state.name} [{result.verdict}] -- {result.reason}")
            for i, step in enumerate(result.plan, 1):
                lines.append(f"    {i}. {step}")
    else:
        lines.append("")
        lines.append("Nothing stranded -- every checkout is clean.")

    shared = dedupe_note(results)
    if shared:
        lines.append("")
        lines.append("Note -- checkouts sharing a remote (one repo, two rows):")
        for url, group in sorted(shared.items()):
            lines.append(f"  {', '.join(group)} -> {url}")
    return "\n".join(lines)


def render_plans(mode: str, planned: list[tuple[Result, Plan]], applied: bool) -> str:
    """The `--branch`/`--sync` report -- the same text whether or not `--yes` ran it.

    Deliberately identical in both modes: a dry run is only trustworthy if what it
    prints is what the real run does, so the plan is rendered from the same `Plan`
    objects the runner consumes.
    """
    verb = "Applied" if applied else "Would run"
    lines = [f"{mode}: {verb.lower()} the following."]
    acting = [(r, p) for r, p in planned if p.acts]
    refused = [(r, p) for r, p in planned if p.refusal]

    if acting:
        for result, plan in acting:
            lines.append(f"\n  {result.state.name} [{result.verdict}] -- {result.reason}")
            n = 0
            for n, step in enumerate(plan.steps, 1):
                lines.append(f"    {n}. git -C {result.state.name} {' '.join(step)}")
            if plan.pr_title:
                lines.append(
                    f"    {n + 1}. gh pr create --base {plan.pr_base} "
                    f"--head {plan.pr_head} --title {plan.pr_title!r}"
                )
                lines.append("       (reuses the existing PR if this branch already has one)")
            if plan.anchor:
                lines.append(f"    -> record home branch '{plan.anchor}' for this worktree")
    else:
        lines.append("\n  Nothing to do -- no checkout is in a state this mode acts on.")

    if refused:
        lines.append(f"\n{len(refused)} checkout(s) skipped:")
        for result, plan in refused:
            lines.append(f"  {result.state.name} -- {plan.refusal}")
    if not applied:
        lines.append("\nDry run -- nothing was changed. Re-run with --yes to apply.")
    return "\n".join(lines)


def render_applied(results: list[Applied]) -> str:
    """What actually happened, including the failures. Failures never abort the
    sweep: one repo that will not fast-forward should not stop the other four."""
    lines: list[str] = []
    failures = [r for r in results if r.failed and not unreached(r)]
    for result in results:
        if result.failed:
            lines.append(f"  {result.name}: FAILED at `{result.failed}`")
            for line in result.error.splitlines():
                lines.append(f"      {line}")
        elif result.ran:
            lines.append(f"  {result.name}: {len(result.ran)} step(s) ok")
            if result.pr_url:
                lines.append(
                    f"      PR {'opened' if result.pr_created else 'already open'} {result.pr_url}"
                )
    if failures:
        lines.append(
            f"\n{len(failures)} checkout(s) failed. Nothing was forced -- git refused, "
            f"which means the state needs a human. Fix and re-run."
        )
    if waiting := [r for r in results if unreached(r)]:
        lines.append(
            f"\n{len(waiting)} checkout(s) could not reach origin after every retry; "
            f"the next pass tries again."
        )
    return "\n".join(lines)


def unreached(result: Applied) -> bool:
    """Whether `result` failed only because GitHub or the network did not answer, after
    `run_step`'s retries: the next scheduled pass retries it, so it is not a refusal."""
    return bool(result.failed) and transient(result.error)


def applied_code(results: list[Applied]) -> int:
    """`run_mode`'s exit code for what `--yes` did: 2 when a step failed on something
    other than the network (`unreached`), else 0. 12a10e2f was retired as an outage and
    filed again by the next one: a run red over an origin nobody could reach sends a
    fixer at nothing."""
    return 2 if any(r.failed and not unreached(r) for r in results) else 0


def run_mode(
    root: Path,
    results: list[Result],
    mode: str,
    apply: bool,
    fetch: bool = True,
    slug: str = "sweep",
    labels: tuple[str, ...] = (),
) -> tuple[str, int]:
    """Plan (and optionally apply) `--branch` or `--sync` across the swept checkouts.

    Returns the report and the exit code: 0 clean, 1 something still needs action,
    2 a step failed other than on the network (`applied_code`).
    """
    planned: list[tuple[Result, Plan]] = []
    for result in results:
        if mode == "branch":
            plan = (
                branch_plan(result.state, slug=slug)
                if result.verdict in BRANCHABLE
                else Plan(refusal=f"{result.verdict} -- not stranded on a home branch")
            )
        elif mode == "ship":
            # No slug: the branch it is standing on already carries the topic.
            plan = ship_plan(result.state, result.verdict, labels=labels)
        else:
            plan = sync_plan(result.state, result.verdict, fetch=fetch)
        # A skipped non-git directory is noise in this report, not a refusal.
        if result.verdict == SKIPPED:
            continue
        planned.append((result, plan))

    # Both dedupes run before `render_plans`, so the dry run shows the steps that
    # will actually run. A plan printed here and skipped there is how the dry run
    # stops being worth reading.
    if mode == "branch":
        # Siblings sharing a ref store would otherwise pick the same new name and
        # the second `checkout -b` would die on it.
        deduped = dedupe_branch_names([(result.state, plan) for result, plan in planned])
        planned = [(result, plan) for (result, _), plan in zip(planned, deduped, strict=True)]
    elif mode == "sync":
        deduped = dedupe_reaps([(result.state, plan) for result, plan in planned])
        planned = [(result, plan) for (result, _), plan in zip(planned, deduped, strict=True)]

    report = render_plans(mode, planned, applied=apply)
    if not apply:
        return report, 1 if any(p.acts for _, p in planned) else 0

    ran = [
        apply_plan(result.state.name, root / result.state.name, plan)
        for result, plan in planned
        if plan.acts
    ]
    detail = render_applied(ran)
    if detail:
        report = f"{report}\n\nResults:\n{detail}"
    return report, applied_code(ran)


def _selection_flags(parser: argparse.ArgumentParser) -> None:
    """Which checkouts a sweep reads, and how it reports them."""
    projects_root.add_flags(parser)
    parser.add_argument(
        "--exclude",
        action="append",
        default=None,
        help="checkout name to skip; repeatable (default: skip nothing)",
    )
    # Paired for the same reason as --dry-run/--yes: spelling the default makes the
    # narrower choice read as one on the command line, and lets a scheduled task's argv
    # say "every checkout" outright rather than by omission.
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument(
        "--all",
        dest="every",
        action="store_true",
        default=True,
        help="sweep every checkout in the workspace (the default)",
    )
    scope.add_argument(
        "--only",
        action="append",
        default=None,
        help=(
            "restrict every mode to these checkouts; repeatable and comma-delimited "
            "values are accepted"
        ),
    )
    parser.add_argument("--json", action="store_true", help="emit JSON instead of the table")
    parser.add_argument(
        "--check",
        action="store_true",
        help="exit 1 when any checkout needs action, 2 when any is blocked",
    )
    # Paired for the same reason as --dry-run/--yes below: both halves are spellable,
    # so a caller's argv says which one it meant.
    fetch_mode = parser.add_mutually_exclusive_group()
    fetch_mode.add_argument(
        "--fetch",
        dest="fetch",
        action="store_true",
        default=True,
        help="fetch every remote before reading its state (the default)",
    )
    fetch_mode.add_argument(
        "--no-fetch",
        dest="fetch",
        action="store_false",
        help="skip `git fetch` (fast, but ahead/behind counts may be stale)",
    )


def _mode_flags(parser: argparse.ArgumentParser) -> None:
    """What a sweep does to what it read: `--branch`, `--ship` or `--sync`, and `--yes`."""
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--branch",
        action="store_true",
        help="cut an agent/... branch under work stranded on a home branch",
    )
    mode.add_argument(
        "--ship",
        action="store_true",
        help=(
            "commit whatever sits on a task branch, push it, and open its PR. "
            "Nothing reads the diff, so the message describes the sweep, not the change"
        ),
    )
    mode.add_argument(
        "--sync",
        action="store_true",
        help="park each worktree on its home branch, fast-forward, drop merged branches",
    )
    # `--dry-run` is redundant with the default and exists anyway. It was written for
    # a picker that had to emit one real token in every branch, and it outlived that
    # picker because spelling the safe half is what makes `--yes` read as a choice on
    # the command line. Same reason new-project.py carries it, and a scheduled task's
    # argv can name either.
    apply_mode = parser.add_mutually_exclusive_group()
    apply_mode.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        default=True,
        help="print what --branch/--sync would do, and change nothing (the default)",
    )
    apply_mode.add_argument(
        "--yes",
        dest="dry_run",
        action="store_false",
        help="actually run --branch/--sync",
    )
    parser.add_argument(
        "--slug",
        default="sweep",
        help=(
            "--branch only: topic for the branch names it cuts (default: sweep -> "
            "agent/sweep-<mmdd>). There is no prompt to derive one from here, so "
            "pass what the stranded work is about when it is worth naming. --ship "
            "ignores it and takes its topic from the branch each checkout is on, "
            "which one sweep cannot supply -- it spans every repo in the workspace"
        ),
    )
    parser.add_argument(
        "--label",
        action="append",
        default=[],
        help=(
            "--ship only: label to create and apply to each opened or reused PR; "
            "repeat for more than one"
        ),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    _selection_flags(parser)
    _mode_flags(parser)
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    if not args.dry_run and not (args.branch or args.ship or args.sync):
        parser.error("--yes has no effect without --branch, --ship or --sync")

    root = projects_root.from_flags(args.root)
    exclude = frozenset(args.exclude) if args.exclude is not None else DEFAULT_EXCLUDE
    try:
        names = managed(project_registry.all_projects(), exclude)
    except (project_registry.RegistryError, OSError) as exc:
        print(f"sweep: {exc}", file=sys.stderr)
        return 2
    if not names:
        print(
            f"sweep: no checkouts registered in {project_registry.REGISTRY_NAME}", file=sys.stderr
        )
        return 2
    known = ", ".join(names)
    names, unknown = select(names, args.only)
    if unknown:
        print(
            f"sweep: --only named {', '.join(unknown)}, which is not registered. "
            f"Known checkouts: {known}",
            file=sys.stderr,
        )
        return 2

    results = sweep(root, names, fetch=args.fetch)

    if args.branch or args.ship or args.sync:
        report, code = run_mode(
            root,
            results,
            "branch" if args.branch else "ship" if args.ship else "sync",
            apply=not args.dry_run,
            fetch=args.fetch,
            slug=args.slug,
            labels=tuple(args.label),
        )
        print(report)
        return code

    if args.json:
        print(
            json.dumps(
                [
                    {
                        "name": r.state.name,
                        "verdict": r.verdict,
                        "reason": r.reason,
                        "plan": r.plan,
                        "state": asdict(r.state),
                    }
                    for r in results
                ],
                indent=2,
            )
        )
    else:
        print(render(results))

    return exit_code(results) if args.check else 0


if __name__ == "__main__":
    sys.exit(main())
