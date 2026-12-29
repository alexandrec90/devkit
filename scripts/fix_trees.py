"""The worktree a fixer is opened in: found, cut, and made able to run its checks.

The tree half of `scripts/fix-prs.py`, split out along the section header that module
already drew. `existing_tree` finds a tree already holding the PR's head branch,
`cut_tree` cuts one under `.claude/worktrees/` when nothing does, `cut_fresh_tree`
cuts a new branch for a failure that has none, `provision_tree`
installs the toolchain into whichever came back without one, `locked_caches` names
what an elevated session left in it that the fixer cannot open, and `provenance` says
who made a reused one. Where a worktree for a
branch goes and what git is asked to do are `scripts/agent_worktrees.py`'s; a matching
live box is `worktree.py`'s, reused and never leased from here.

Every function here is tested in `tests/test_fix_prs.py` (see `COVERED_BY` in
`tests/test_test_contract.py`); the two that cut take a runner.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import agent_worktrees as aw
import carried_sessions
import disposable_tree
import fix_reports
import ship_intent
import stray_worktree as stray
import sweep
import tree_database
import tree_provision
import worktree
import worktree_env

# `project_python.VENV_DIR`, spelled out rather than imported: the fix pass is a
# scheduled job, and importing that module puts its spawns -- `re_exec` streams, so it
# cannot take `NO_WINDOW` -- in the set `tests/test_scheduled_jobs.py` checks, for a
# string. `worktree.plan_provision` writes the same literal.
VENV_DIR = ".venv"

# The files a project names its test runner in, and where an install puts the runner's
# console script inside `.venv`: Windows, then POSIX.
DEPENDENCY_FILES = ("pyproject.toml", "requirements-dev.txt")
PYTEST_SCRIPTS = ("Scripts/pytest.exe", "bin/pytest")

# A tool cache an elevated run leaves owner-only (`locked_caches`), and the environment
# variable that sends that tool's next run somewhere else.
LOCKABLE = {".pytest_cache": "PYTEST_ADDOPTS=-p no:cacheprovider"}


def existing_tree(project_dir: Path, branch: str) -> tuple[Path | None, str]:
    """Return a reusable tree, an unheld branch `(None, "")`, or `(None, refusal)`.

    Git permits only one worktree per branch. Reuse agent worktrees and matching live
    boxes; name the directory for other holders rather than attempting another cut. One
    whose session another PC went on with is refused while it holds work of its own: a
    fixer there would build on, and push, the older copy (`carried_sessions.py`).
    """
    listed = sweep.git_for(project_dir)("worktree", "list", "--porcelain")
    if listed.returncode != 0:
        return None, f"git could not list the worktrees of {project_dir}"
    held, nested = aw.holder(project_dir, listed.stdout, branch)
    if not held:
        return None, ""
    if why := carried_sessions.not_for_a_fixer(held):
        return None, f"{branch} is checked out at {held}, and {why}"
    if not nested:
        # Upgrade PRs already have a box on their head branch. Reuse it just as
        # agent-box attach does, without creating a tree or changing its lease.
        root = project_dir.parent
        for box in worktree.live_boxes(root).values():
            if (
                box.project == project_dir.name
                and box.branch == branch
                and Path(held).resolve() == worktree.box_path(root, box.name).resolve()
            ):
                return Path(held), ""
        return None, stray.refusal(project_dir, held, branch)
    return Path(held), ""


# What each git call that clears a cut the clock ended may take. Short, since it runs past
# the caller's deadline, inside what the fix pass keeps for its record.
DISCARD_TIMEOUT = 30.0


def _past_deadline(argv: list[str], _timeout: float) -> subprocess.CompletedProcess[str]:
    """`disposable_tree`'s runner for `discard_cut`: `run_to_files`, which `sweep.until`
    does not reach, since the deadline has passed by the time there is a cut to clear."""
    return sweep.run_to_files(argv, DISCARD_TIMEOUT)


def discard_cut(project_dir: Path, path: Path, branch: str = "") -> None:
    """Clear a `git worktree add` that `sweep.until` ended part way, and `branch` when the
    cut made it.

    Ended by force, git cleans up nothing: it leaves half a checkout locked
    `initializing`, which reads as a session's to every reaper and, on a PR's head, as the
    tree to open the next fixer in. No session was ever in it, so nothing in it is work.
    """
    left = disposable_tree.destroy(project_dir, path, _past_deadline)
    if left:
        print(f"  {left}", file=sys.stderr)
    elif branch:
        _past_deadline(["git", "-C", str(project_dir), "branch", "-D", branch], DISCARD_TIMEOUT)


def cut_tree(project_dir: Path, branch: str, runner=ship_intent.run_quiet) -> Path | None:
    """Cut a default-tier worktree on the PR's own head branch. None when git refused, or
    when the caller's deadline (`sweep.until`) ended the cut, which is then cleared.

    The fetch first is `agent-worktree.create`'s and for its reason: a checkout that has
    not fetched is however stale it last was, and here that decides the question below
    it -- whether `origin/<branch>` exists at all is what tells a branch this machine has
    never seen from a PR whose head this checkout simply has not heard about yet.
    """
    git = sweep.git_for(project_dir)
    runner(["git", "-C", str(project_dir), "fetch", "--quiet", "origin"], check=False)
    local = git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0
    remote = git("rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}").returncode
    if not local and remote != 0:
        print(f"  origin has no branch {branch} in {project_dir.name}", file=sys.stderr)
        return None
    root = aw.default_root(project_dir)
    taken = [entry.name for entry in root.iterdir()] if root.is_dir() else []
    path = root / aw.tree_name(branch, taken)
    argv = ["git", "-C", str(project_dir), *aw.add_steps(branch, str(path), local)]
    if (code := runner(argv, check=False).returncode) != 0:
        if code == sweep.TIMED_OUT and path.exists():
            discard_cut(project_dir, path)
        return None
    # Nothing is written to make this appear in the delete dropdown, because that menu
    # has no file behind it: `agent-worktree.py rows` scans `git worktree list
    # --porcelain` when the picker opens, and `aw.nested` selects exactly the directory
    # cut above. The worktree you just cut is in the list because it exists.
    return path


def provision_tree(
    tree: Path,
    plan=worktree.plan_provision,
    run=worktree.run_provision,
    database=tree_database.ensure,
) -> list[str]:
    """Install the toolchain into a tree that has no `.venv`; the notes to print.

    A linked worktree checks out tracked files only, and neither `git worktree add` nor
    `claude --worktree` -- which cut most of the trees `existing_tree` reuses -- installs
    anything. So every fixer opened in a checkout that could not run its own tests or
    linter, and spent its first turns on `uv sync` before it could verify the fix it
    was sent for. A tree that already has a `.venv` is left alone, since a reused one may
    hold a session still working and a warm `uv sync` there buys nothing. The exceptions
    are a `.venv` missing the pytest its project names (`venv_lacks_pytest`) and a
    frontend tier whose `node_modules` holds no finished install
    (`tree_provision.frontend_missing`): installing what is absent takes nothing away
    from anyone. A failed install is a note, not a refusal -- the fixer is told to
    close that gap itself.

    Every tree, reused or not, also gets the database its `DATABASE_URL` names started
    when nothing answers there (`tree_database.ensure`, f9ad1eed): a fixer whose tests
    time out on the connection starts a throwaway one by hand instead.
    """
    started = database(tree)
    complete = (tree / VENV_DIR).is_dir() and not venv_lacks_pytest(tree)
    if complete and not tree_provision.frontend_missing(tree):
        return started
    steps = plan(tree)
    if not steps:
        return started
    _, notes = run(tree, steps)
    return [*notes, *started]


def venv_lacks_pytest(tree: Path) -> bool:
    """Whether the tree's own `.venv` is missing the pytest its project depends on.

    A bare `uv run pytest` in a `claude --worktree` tree builds a `.venv` without the dev
    extra (2ca551a4), and `provision_tree` used to trust any `.venv` it found, so the
    fixer reusing that tree spent its first turns on `uv sync` anyway. The console script
    is read off the disk rather than imported, so no interpreter is spawned per dispatch.
    A borrowed `.venv` -- linked to the checkout's -- is the checkout's to sync, so it is
    not judged, and neither is a project whose dependency files never name pytest.
    """
    venv = tree / VENV_DIR
    if worktree_env.borrowed(venv) is not None:
        return False
    named = False
    for name in DEPENDENCY_FILES:
        try:
            named = named or "pytest" in (tree / name).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
    if not named:
        return False
    return not any((venv / script).is_file() for script in PYTEST_SCRIPTS)


def locked_caches(tree: Path, opener=os.scandir) -> dict[str, str]:
    """The entries of `LOCKABLE` at `tree`'s root this process may not even open, each
    with the setting that routes around it.

    Python's `mkdtemp` makes a directory owner-only, and pytest makes its cache with it,
    so a reused tree an *elevated* session ran pytest in holds a `.pytest_cache` whose
    owner is Administrators -- deny-only in the pass's token and in the fixer's. Nothing
    unelevated can open, rename or delete it (probed: `os.rename` in place is refused
    too), so it cannot be cleared from here; the fixer is told instead, or it spends
    turns finding `WinError 5` (sports_betting #48's, 2026-09-29). ruff and mypy make
    theirs with a plain `mkdir`, which inherits the tree's ACL, so they are not listed.
    """
    locked: dict[str, str] = {}
    for name, setting in LOCKABLE.items():
        try:
            with opener(tree / name):
                pass
        except PermissionError:
            locked[name] = setting
        except OSError:
            continue
    return locked


# The well-known SID of `BUILTIN\Administrators`, which owns what an elevated process
# creates on Windows (see `git_trust.py`).
ADMINISTRATORS_SID = "S-1-5-32-544"


def owner_sid(path: Path) -> str:
    """The string SID of `path`'s owner; "" off Windows or when it cannot be read.

    `sys.platform` for the reason `wt_profile.is_elevated` gives: it is the spelling of
    "not Windows" mypy narrows on the Linux CI, where `ctypes.windll` does not exist.
    """
    if sys.platform != "win32":
        return ""
    import ctypes

    advapi32, kernel32 = ctypes.windll.advapi32, ctypes.windll.kernel32
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    owner, descriptor, text = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
    # SE_FILE_OBJECT (1), OWNER_SECURITY_INFORMATION (1); the owner points into the
    # descriptor, which is the one allocation to free.
    failed = advapi32.GetNamedSecurityInfoW(
        str(path), 1, 1, ctypes.byref(owner), None, None, None, ctypes.byref(descriptor)
    )
    if failed:
        return ""
    try:
        if not advapi32.ConvertSidToStringSidW(owner, ctypes.byref(text)) or not text.value:
            return ""
        try:
            return ctypes.wstring_at(text.value)
        finally:
            kernel32.LocalFree(text)
    finally:
        kernel32.LocalFree(descriptor)


def provenance(tree: Path, owner=owner_sid) -> str:
    """Who made a tree the pass is reusing, as its fixer is told; always a sentence.

    `existing_tree` hands a fixer whichever tree holds the PR's head, and that is often
    an operator's own `claude --worktree` checkout, elevated on this machine. Nothing
    said so, and two devkit sessions each spent about eight calls proving that the
    Administrators-owned tree they were in was the operator's and not the dispatcher's
    (df43b14e). The pass's own mark is `fix_reports.ORIGIN_FILE` or a dispatch stamp,
    read before this dispatch stamps it.
    """
    if (tree / fix_reports.ORIGIN_FILE).is_file() or fix_reports.read_stamp(tree):
        maker = "the fix pass cut it for an earlier fixer"
    else:
        maker = (
            "a session a person started made it -- a claude --worktree or a git worktree "
            "add, not the fix pass"
        )
    elevated = owner(tree) == ADMINISTRATORS_SID
    how = (
        ", elevated: the Administrators group owns it, so what that session wrote may "
        "refuse you and nothing unelevated can take it back"
        if elevated
        else ""
    )
    return f" This tree was not cut for you: {maker}{how}. That is settled; spend no turns on who made it."


# How many of the base's newest merged PRs `squashed_base` compares against the branch.
SQUASH_LOOKBACK = 30


def squashed_base(tree: Path, base: str, git_for=sweep.git_for, gh_for=sweep.gh_for) -> str:
    """`#N (head <sha>, squashed as <sha>)` for a PR `origin/<base>` squash-merged from
    commits this branch still carries; "" for none, or when git or `gh` cannot say.

    ibkr_trader #98 carried #96's two commits, which main held only as their squash, so
    the merge base predated both and `git merge origin/main` called eight files add/add;
    its resolver found the true base by hand (6c10216b). A PR whose head this branch
    holds but `origin/<base>` does not was squashed or rebased in, not merged.
    """
    git = git_for(tree)
    git("fetch", "--quiet", "origin", base)
    fields = "number,headRefOid,mergeCommit"
    listed = gh_for(tree)(
        "pr",
        "list",
        "--state",
        "merged",
        "--base",
        base,
        "--limit",
        str(SQUASH_LOOKBACK),
        "--json",
        fields,
    )
    try:
        rows = json.loads(getattr(listed, "stdout", "") or "[]")
    except ValueError:
        return ""
    for row in rows if getattr(listed, "returncode", 1) == 0 and isinstance(rows, list) else []:
        head = str(row.get("headRefOid") or "")
        squash = str((row.get("mergeCommit") or {}).get("oid") or "")
        if not head or not squash:
            continue
        carried = git("merge-base", "--is-ancestor", head, "HEAD").returncode == 0
        if carried and git("merge-base", "--is-ancestor", head, f"origin/{base}").returncode == 1:
            return f"#{row.get('number')} (head {head[:7]}, squashed as {squash[:7]})"
    return ""


def base_lag(tree: Path, base: str, git_for=sweep.git_for) -> str:
    """How far the tree's HEAD is behind a freshly fetched `origin/<base>`; "" only when
    git says it carries the base's tip.

    The plan reads `behind` once, at the start of the pass, and a base can move before
    the tree opens: carameli #474's fixer was told its head was "already up to date with
    its base" while master held the brotli bump that was the whole fix.
    """
    git = git_for(tree)
    git("fetch", "--quiet", "origin", base)
    counted = git("rev-list", "--count", f"HEAD..origin/{base}")
    said = str(getattr(counted, "stdout", "") or "").strip()
    if getattr(counted, "returncode", 1) != 0 or not said.isdigit():
        return f"git could not say whether it carries origin/{base}"
    n = int(said)
    return f"origin/{base} has {n} commit{'s' * (n != 1)} it does not" if n else ""


def _free_name(branch: str, taken: set[str], retired) -> str:
    """`branch`, or the next `-N` in its family, past every name in `taken` and every
    name `retired` says a merged PR already used. A `retired` that raises, or runs out
    of `worktree.MAX_RETIRED_ATTEMPTS`, leaves the last candidate: the commit policy
    still carries a retired name off at commit time."""
    taken = set(taken)
    name = branch
    for _attempt in range(worktree.MAX_RETIRED_ATTEMPTS + 1):
        family = ship_intent.next_free_name(branch, taken)
        name = branch if family == f"{branch}-2" and branch not in taken else family
        spent = False
        if retired is not None:
            with contextlib.suppress(Exception):
                spent = bool(retired(name))
        if not spent:
            return name
        taken.add(name)
    return name


def cut_fresh_tree(
    project_dir: Path,
    branch: str,
    base: str,
    runner=ship_intent.run_quiet,
    retired: Callable[[str], bool] | None = None,
) -> tuple[Path | None, str]:
    """Cut a default-tier worktree on a new `branch` off `origin/<base>`.

    The branch is renamed with a counter when the checkout or origin already has one in
    its family: two clicks on two different nightlies of one project on one day want two
    branches, and git would otherwise refuse the second with the first's name. Origin
    counts because the reaper deletes a merged tree's local branch and leaves origin's,
    so a local-only probe cut #589's merged head a second time (fix-harness-ledger-1009).

    Refs are not enough either: another PC's fixer branch merges and GitHub deletes it
    before this checkout ever fetched it, so this PC counts to the same `-N` and cuts
    the merged PR's head again (`agent/fix-harness-ledger-1219-12`, #1165, ledger group
    7aef2a5e). So each candidate is also put to `retired` -- "has a PR from this name
    merged?", `worktree.retired_branch_probe`'s question and the commit policy's -- and
    re-rolled past one that has, failing open as `worktree._unretired_branch` does.
    """
    git = sweep.git_for(project_dir)
    runner(["git", "-C", str(project_dir), "fetch", "--quiet", "origin"], check=False)
    listed = git(
        "for-each-ref",
        "--format=%(refname:short)",
        f"refs/heads/{branch}*",
        f"refs/remotes/origin/{branch}*",
    )
    branches = {ref.removeprefix("origin/") for ref in (listed.stdout or "").split()}
    if retired is None:
        retired = worktree.retired_branch_probe(project_dir)
    name = _free_name(branch, branches, retired)
    root = aw.default_root(project_dir)
    taken = [entry.name for entry in root.iterdir()] if root.is_dir() else []
    path = root / aw.tree_name(name, taken)
    # `--no-track`, as `create` is: the upstream belongs to the first push, not to the
    # default branch the worktree was cut from, which is where a bare push would land.
    add = ("worktree", "add", "--no-track", "-b", name, str(path), f"origin/{base}")
    argv = ["git", "-C", str(project_dir), *add]
    if (code := runner(argv, check=False).returncode) != 0:
        if code == sweep.TIMED_OUT and path.exists():
            discard_cut(project_dir, path, name)
        return None, name
    return path, name
