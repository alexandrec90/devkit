#!/usr/bin/env python3
"""Reap a session worktree whose PR has merged, and the compose project it started.

`claude --worktree` and the fix pass (`fix-prs.py`, `agent-worktree.py new`) cut trees
under `<checkout>/.claude/worktrees/`. `worktree.py reconcile` reaps only the box tier,
and nothing else ever removed one of these: 30 stood in devkit and 20 in carameli on
2026-09-26, most of them for PRs merged days before. Two costs followed.

- **A stack left running.** Each tree gets its own `COMPOSE_PROJECT_NAME` in `.env`, so
  a fixer that brings the stack up leaves a second copy of it behind -- carameli's
  `carameli-fix-nightly-0919` held 1.3 GB for days after its PR merged.
- **A stale copy of the harness.** A tree keeps the vendored rules and skills it was cut
  with, and 21 of 25 trees on 2026-09-20 still told a session to push. A session reopened
  in one reads instructions devkit has since withdrawn.

The verdict is deliberately narrow, because a tree can hold the only copy of work:

- the tree is in an agent tier (never the checkout, never a box: those have owners);
- git does not report it locked, and no session has written a transcript in it for
  `QUIET_HOURS` -- a lock is not enough alone, since a session does not always take one;
- `git status --porcelain` is empty -- nothing uncommitted, nothing untracked;
- its branch has a **merged** PR whose head is the tree's `HEAD`, or GitHub lists that
  `HEAD` among a merged PR's commits (`pr_holding`), so every commit in the
  tree is on the remote and in the default branch. The first alone kept 17 landed trees
  across five checkouts on 2026-12-25, the oldest twenty days: a branch that merged twice,
  and one that gained a commit on GitHub after its tree's last.

**A tree whose session never got a word in is the one other tree that may go.** The pass
cuts a tree, then sends a session at it; when the launcher refuses or the login has
lapsed it judges the session dead and sends again, in a new tree. Those trees hold
nothing, and no PR will ever name them, so the verdict above kept them for good: 150 of
the machine's 272 on 2026-11-05, 94 of them photolab's, one a half hour for three days.
Each was a `git status` in every delete dropdown and every pass here, until worktreeRow
went past its budget. `stillborn` asks for the pass's own stamp saying so, `QUIET_HOURS`
old, and for every commit of its `HEAD` to be on origin. The rest of the verdict still
holds, and `STILLBORN_PER_PASS` bounds what one pass spends on a backlog.

**So may a dispatched tree whose PR was closed unmerged.** A fixer whose work was given
up -- its PR closed by a person, or by the pass superseding it -- left a provisioned tree,
`.venv` and `node_modules` included, that no merged PR will ever name, and on a PC with a
small disk those add up to the floor `job_claims.DISK_FLOOR_MB` stops work at. The tree
must carry the pass's stamp (`dispatched`), so a person's tree never qualifies, and its
PR's head must be its `HEAD`, so every commit is still on GitHub under that PR. The rest
of the verdict holds; `closed_heads` is a second `gh` call, made only for a checkout with
such a tree.

**And so may a tree that never held a commit of its own** (`holds_nothing`): its `HEAD`
is on origin's default branch, so a session that ended with nothing to ship left it, and
no PR will ever name it -- nor that `HEAD`, when the session landed a PR and moved back
onto origin's commit. The rest of the verdict holds, quiet hours included, and it
shares the stillborn trees' `STILLBORN_PER_PASS`.

**A tree nothing will ever let go is named, not kept in silence** (`_Sweep.unlanded`). A
commit pushed minutes after its PR merged is in no PR: devkit's
`fix-harness-ledger-1201-10` and a d2-trader tree stood 24 days so, one landed since under
other commits and one not, and no log said either (8da0f9a2). Such a tree is never reaped
here, since whether its work is wanted is a judgement; after `STRANDED_HOURS` the artifact
names it and `fix_stranded.py` files it for a session to land or drop.

**So is a tree holding files nobody committed** (`_Sweep.unsaved`), once neither a session
nor an edit has touched it for `STRANDED_HOURS`. Such a tree was kept without a word: at
the fleet audit of 2026-12-27 eight stood on desktop-b9fc8vp with
up to 1,700 changed lines each, the oldest since September.

**Unless another PC went on with its session** (`_Sweep.elsewhere`). agent-terminal carries
a session's worktree between PCs, and the copy left behind looks like either tree above:
naming it would send a fixer to commit and push the older work. `carried_sessions.py` says
which copy is older. One that is clean and landed is still reaped: nothing is only there.

**A checkout git never finished is nobody's** (`_Sweep.half_cut`). `git worktree add` locks
a tree `initializing` while it works, and one ended by force leaves that lock, which read
as a session's: two rescue trees and an after-merge one stood so for up to 45 days. It
goes once quiet, unless a commit is only there, or files are and a session has spoken in
it, which make it an unsaved tree like any other.

Anything else keeps the tree, with the reason. The compose project goes first, scoped
with `-p` to the tree's own name; a name equal to the checkout's would be the static
checkout's stack and is refused. The worktree is removed without `--force`, so git's
own refusal stands. The branch is left alone.

**A session still standing in the tree keeps it, however quiet.** Twelve silent hours
are a person away overnight as often as a session that ended: an agent-terminal tab's
session landed its PR, idled until morning, and found its tree reaped, so its next change
was made on a branch in the main checkout every tab shares (4a69f5c7). Before a reap
`claude agents` is asked, once per pass, as `worktree.py reconcile` asks it of a box
(`box_teardown.vacate`): a live interactive or working session keeps the tree, a finished
background fixer is stopped first, and no answer keeps every tree it would have cleared.
A tool that is not Claude Code is on no such list and writes no transcript, so the cut of
the tree counts as activity (`idle_seconds`) and Windows is asked whether any process
stands in the directory (`box_teardown.stood_in`): a local client agent-terminal had
started eight minutes before lost its tree's every file under it (3649c5a3).

**A stack the reap would not take down keeps its tree.** A long-lived service brought up
from a session tree runs under the project's own name, which is refused above, and its
gitignored `.env` leaves the tree clean: productivity-tracker's whole stack ran from a
tree its PR would have reaped out from under it (74eb1164). `running_stacks` asks the
engine, and the artifact names the tree each pass until that stack moves to the checkout.
The tree's own `COMPOSE_PROJECT_NAME` still comes down with it, running or not.

**A removal Windows refuses partway is finished, not left.** `git worktree remove`
deletes the `.git` link and the registration before the ignored `.venv`, so one file the
filesystem refused (`Invalid argument`, devkit's `fix-harness-ledger-0928` on
2026-09-29) left a husk no later `worktree list` names and no pass would ever clear. A
filesystem-level failure is finished with `box_teardown.force_remove_box`, the box
tier's own fallback, and a husk already standing in the tier -- no `.git`, unregistered,
quiet for `QUIET_HOURS` -- is removed the same way. A dirty-tree refusal keeps its `.git`
and so is never finished by hand.

**What only an administrator can delete is named, not failed.** An elevated session's
pytest left a `.pytest_cache` in a carameli tree that grants Administrators alone
(`box_teardown.unopenable`), and the unelevated scheduled reap failed on it every run --
so the ledger sent a fixer after it every run. One this user owns the pass reopens and
deletes itself (`box_teardown.reopen`). For the rest the line says which directory and gives the
elevated command, and `fix_stranded.py` files it once, for a fixer to run over SSH; an
elevated pass that still fails is an ordinary failure.

**A stopped Docker engine keeps the tree, and is not a failure.** `compose down` cannot
reach it, so the scheduled reap failed on every tree with a stack while Docker Desktop
was stopped and the ledger sent a fixer after each run (3dfd297d, five times; one fix
lived only in an uncommitted tree and never shipped). The tree waits whole, as `reconcile`
makes a box wait (`worktree.docker_engine_down`); the signs are
`box_teardown.DAEMON_DOWN_SIGNS`. A wedged engine behind a running Desktop is the same
case in words no sign names, so a failure the signs miss asks the engine itself
(`ENGINE_PROBE`) before it is called the stack's.

Run by `reap-stale.py`, the scheduled pass for what agent sessions leave behind.
Tested in `tests/test_session_trees.py`.
"""

from __future__ import annotations

import datetime as _dt
import json
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "hooks"))
import bg_sessions
import box_teardown
import carried_sessions
import fix_reports
import project_registry
import rc_machine
import sweep
import worktree_tiers as wt
import wt_profile

Run = Callable[..., subprocess.CompletedProcess[str]]
Remove = Callable[[Path], tuple[str, list[str]]]

# Two weeks of devkit's PRs, the busiest repository. An older one is `pr_holding`'s.
MERGED_LOOKBACK = 200

# Untracked files the harness generates into a tree (`codex-session-start.py`, from
# `CLAUDE.md` and the settings), ignored by devkit's `.gitignore` today but not by the
# one a tree cut before that carries. Regenerable, so they hold no work.
GENERATED = frozenset({"AGENTS.md", ".codex/config.toml"})

# How long a tree's sessions must have been silent. A session resumed in a finished tree
# to start the next piece of work is clean and merged until its first edit.
QUIET_HOURS = 12
# How long `claude agents` or `claude stop` may take; `worktree.PROBE_TIMEOUT`'s bound.
PROBE_TIMEOUT = 60.0

# The states `fix_reports` judges a session dead in without its having done anything.
# `NO_OUTCOME` and `INTERRUPTED` are not here: those sessions worked, and may have left work.
STILLBORN = (
    fix_reports.NEVER_STARTED,
    fix_reports.LOGGED_OUT,
    fix_reports.UNTRUSTED,
    fix_reports.HOOK_BLOCKED,
)
# How many stillborn trees one pass of one checkout removes. Each deletes a whole tree,
# and the job has to finish before its next fire whatever backlog it finds.
STILLBORN_PER_PASS = 10
MERGED_SAID = "its PR merged"
STILLBORN_SAID = "its session never started"
ABANDONED_SAID = "its PR closed unmerged"
EMPTY_SAID = "it holds no commit of its own"
LANDED_SAID = "a merged PR holds its commits"
UNLISTED = "a process `claude agents` does not list"

# `pr_holding`'s answers, and what `gh` says of a commit GitHub was never given.
MERGED, OPEN, NO_PR, UNASKED = "merged", "open", "no PR", "unasked"
UNKNOWN_COMMIT = "No commit found for SHA"
# How long a clean tree whose commits no PR holds stands before the artifact names it:
# past a weekend, so a person's unfinished work is not handed to a fixer over one.
STRANDED_HOURS = 72
# The line `fix_stranded.STRANDED_LINE` reads.
STRANDED_SAID = f"no PR holds its commits, and it has been quiet over {STRANDED_HOURS}h -- kept"
# The line `fix_stranded.UNSAVED_LINE` reads.
UNSAVED_SAID = f"it holds work saved nowhere else, untouched for over {STRANDED_HOURS}h -- kept"
# `_held`'s reason for a tree with work in it.
DIRTY = "holds uncommitted or untracked files"
# Git's own reason on the lock it takes while `git worktree add` works.
INITIALIZING = "initializing"
HALF_CUT_SAID = "git never finished cutting it"

# `reap`'s answer when `compose down` could not reach Docker's engine. The tree is kept
# whole rather than removed: its stack's containers and volumes would outlive it with
# nothing left to name them, so no later pass could tear them down.
ENGINE_DOWN = (
    "kept -- Docker's engine is not answering, so its stack cannot be torn down; "
    "the next pass with the engine up reaps it, stack and all"
)

# What `down_stack` asks the engine when `compose down` failed in words that name no
# unreachable engine: the cheapest question about every container rather than one. A
# wedged engine fails in spellings no list of signs keeps up with -- a 500 on the
# container listing at 2026-10-09 17:00, under a restart collectors.py held for a live
# scrape (41383e56) -- so a failure is read as the engine's when the engine cannot
# answer this either.
ENGINE_PROBE = ["docker", "ps", "-q"]

# Each running container's compose project and the directory it was brought up from.
RUNNING_STACKS = [
    "docker",
    "ps",
    "--format",
    '{{.Label "com.docker.compose.project"}}\t{{.Label "com.docker.compose.project.working_dir"}}',
]

# Each way a removal here fails: a marker its artifact line carries, and the kind
# `reap-stale.cause_line` files it under on the ledger. The line names the tree and the
# file the filesystem refused; the kind names neither, so one defect is one ledger group
# whichever tree it hit (9d0f1476). A line's first marker decides it, so the fallback's
# failure is listed before the bare git refusal it also contains.
HUSK_REFUSED = "could not remove its husk"
REAP_REFUSED = "could not reap"
FAILURE_KINDS = {
    HUSK_REFUSED: "a session tree's husk could not be removed",
    f"{REAP_REFUSED}: compose down": "a merged session tree's stack would not come down",
    "and finishing it failed": "a merged session tree could not be removed after git refused it",
    f"{REAP_REFUSED}: git worktree remove": "git refused to remove a merged session tree",
}


@dataclass(frozen=True)
class Tree:
    path: Path
    branch: str
    head: str
    locked: bool
    lock: str = ""  # the lock's reason, when git or whoever took it gave one


def parse_trees(porcelain: str) -> list[Tree]:
    """Every worktree in `git worktree list --porcelain`, with its lock."""
    found: list[Tree] = []
    fields: dict[str, str] = {}
    for line in [*(porcelain or "").splitlines(), ""]:
        if line.strip():
            key, _, value = line.partition(" ")
            fields[key] = value.strip()
            continue
        if "worktree" in fields:
            found.append(
                Tree(
                    path=Path(fields["worktree"]),
                    branch=fields.get("branch", "").removeprefix("refs/heads/"),
                    head=fields.get("HEAD", ""),
                    locked="locked" in fields,
                    lock=fields.get("locked", ""),
                )
            )
        fields = {}
    return found


def merged_heads(payload: str) -> dict[str, str]:
    """`{head branch: head sha}` from `gh pr list --state merged --json headRefName,headRefOid`."""
    try:
        rows = json.loads(payload or "[]")
    except json.JSONDecodeError:
        return {}
    return {
        row["headRefName"]: row["headRefOid"]
        for row in reversed(rows)  # newest first: of two PRs from one branch, the later wins
        if isinstance(row, dict) and row.get("headRefName") and row.get("headRefOid")
    }


def pr_holding(tree: Tree, gh: Run) -> str:
    """What GitHub says of the PRs that list `tree`'s `HEAD` among their commits: `MERGED`,
    else `OPEN`, else `NO_PR`; `UNASKED` when it gave no answer.

    `merged_heads` compares one head per branch, out of the last `MERGED_LOOKBACK` PRs, so
    it cannot name a tree whose branch gained a commit on GitHub before the merge (an
    `update-branch`, a resolver in another tree), whose work a second PR carried under
    another name, or whose PR is older than the window. A `HEAD` GitHub does not know was
    never pushed, and that is an answer: no PR holds it."""
    asked = gh("api", f"repos/{{owner}}/{{repo}}/commits/{tree.head}/pulls")
    if asked.returncode != 0:
        return NO_PR if UNKNOWN_COMMIT in (asked.stderr or "") else UNASKED
    try:
        rows = json.loads(asked.stdout or "[]")
    except json.JSONDecodeError:
        return UNASKED
    if not isinstance(rows, list):
        return UNASKED
    found = [row for row in rows if isinstance(row, dict)]
    if any(row.get("merged_at") for row in found):
        return MERGED
    return OPEN if any(row.get("state") == "open" for row in found) else NO_PR


def compose_name(tree: Path) -> str:
    """The tree's own `COMPOSE_PROJECT_NAME` from its `.env`; `""` when it set none."""
    try:
        text = (tree / ".env").read_text(encoding="utf-8")
    except OSError:
        return ""
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() == "COMPOSE_PROJECT_NAME":
            return value.strip().strip("'\"")
    return ""


def changes(tree: Path, run: Run) -> tuple[list[str], list[str]] | None:
    """`(work, noise)` in the tree; None when its status cannot be read.

    Noise is what holds no work: an untracked `GENERATED` file, and a tracked file whose
    only change is its line endings -- `git diff` shows nothing for it, but `status`
    lists it (carameli's `.secrets.baseline` rewritten CRLF, in six trees). Every file is
    asked for: a folder git tracks nothing in is otherwise one line, `?? .codex/`, which is
    no `GENERATED` name, and kept six empty trees for six weeks (2026-12-27).
    """
    status = run(["git", "-C", str(tree), "status", "--porcelain", "--untracked-files=all"])
    if status.returncode != 0:
        return None
    work: list[str] = []
    noise: list[str] = []
    for line in status.stdout.splitlines():
        code, path = line[:2], line[3:].strip().strip('"')
        if code == "??" and path in GENERATED:
            noise.append(path)
        elif (
            code == " M"
            and run(["git", "-C", str(tree), "diff", "--quiet", "--", path]).returncode == 0
        ):
            noise.append(path)
        elif line.strip():
            work.append(path)
    return work, noise


def idle_seconds(tree: Path, store: Path | None = None, now: float | None = None) -> float | None:
    """Seconds since `tree` was cut or a session last wrote a transcript in it, whichever
    is later; None when unknowable.

    The cut counts because the store answers "infinitely long ago" for a directory it has
    never heard of, and a tool that is not Claude Code writes nothing there: a tree
    agent-terminal cut for a local client was reaped under it eight minutes later
    (3649c5a3). `git worktree add` writes the `.git` link once; a husk has none, and its
    own mtime is when the removal that made it stopped.
    """
    last = rc_machine.last_activity(tree, rc_machine.sessions_store() if store is None else store)
    if last is None:
        return None
    for made in (tree / ".git", tree):
        try:
            last = max(last, made.stat().st_mtime)
            break
        except OSError:
            continue  # no link: a husk, or a tree already gone
    return (time.time() if now is None else now) - last


def stillborn(tree: Tree, run: Run, now: _dt.datetime | None = None) -> bool:
    """Whether the pass cut `tree` for a session that never spoke, and no commit is only here.

    Read from the stamp the pass wrote, so a tree a person made never qualifies. The commit
    check is not redundant: a re-send reuses a PR's tree, whose commits a stamp knows
    nothing about. Anything unreadable answers False, and that keeps the tree.
    """
    stamp = fix_reports.read_stamp(tree.path)
    if stamp.get("dead") not in STILLBORN:
        return False
    try:
        sent = _dt.datetime.fromisoformat(str(stamp.get("when", "")))
        age = (now or _dt.datetime.now(_dt.UTC)) - sent
    except (ValueError, TypeError):  # TypeError: a stamp with no offset, against an aware now
        return False
    if age < _dt.timedelta(hours=QUIET_HOURS):
        return False
    return on_origin(tree, run)


def on_origin(tree: Tree, run: Run) -> bool:
    """Whether every commit of `tree`'s `HEAD` is on some branch of origin."""
    only_here = run(
        ["git", "-C", str(tree.path), "rev-list", "--count", tree.head, "--not", "--remotes=origin"]
    )
    return only_here.returncode == 0 and only_here.stdout.strip() == "0"


def spoken_in(tree: Path) -> bool:
    """Whether a session ever wrote a transcript in `tree`; True when that is unknowable."""
    return rc_machine.last_activity(tree, rc_machine.sessions_store()) != 0.0


def touched_seconds(tree: Path, files: Sequence[str], now: float | None = None) -> float:
    """Seconds since the newest of `files` in `tree` was written: an edit made by hand
    leaves no transcript. Infinite when none can be read, as deletions cannot."""
    newest = 0.0
    for name in files:
        try:
            newest = max(newest, (tree / name).stat().st_mtime)
        except OSError:
            continue
    return (time.time() if now is None else now) - newest if newest else float("inf")


def holds_nothing(tree: Tree, run: Run) -> bool:
    """Whether every commit of `tree`'s `HEAD` is already on origin's default branch, so
    the tree never held a commit of its own.

    A session that ended with nothing to ship -- a fixer whose work was all ledger
    resolutions, an auditor that found the fleet in order -- leaves such a tree, and no
    PR will ever name it: seven of the fleet auditor's stood on desktop-900mt6f on
    2026-12-20, the oldest ten days old. Anything git cannot answer keeps the tree."""
    base = run(["git", "-C", str(tree.path), "rev-parse", "--abbrev-ref", "origin/HEAD"])
    ref = base.stdout.strip() if base.returncode == 0 else ""
    if not ref.startswith("origin/"):
        return False
    only = run(["git", "-C", str(tree.path), "rev-list", "--count", tree.head, "--not", ref])
    return only.returncode == 0 and only.stdout.strip() == "0"


def closed_heads(payload: str) -> dict[str, str]:
    """`{head branch: head sha}` of the PRs closed without merging, from
    `gh pr list --state closed --json headRefName,headRefOid,state` -- which lists the
    merged ones too, so a row is kept only when its state says `CLOSED`."""
    try:
        rows = json.loads(payload or "[]")
    except json.JSONDecodeError:
        return {}
    return {
        row["headRefName"]: row["headRefOid"]
        for row in rows
        if isinstance(row, dict)
        and row.get("state") == "CLOSED"
        and row.get("headRefName")
        and row.get("headRefOid")
    }


def dispatched(tree: Tree) -> bool:
    """Whether the fix pass or the queue cut `tree` and sent a session at it: it carries
    their stamp (`fix_reports.STAMP_FILE`), which a tree a person made never does."""
    return bool(fix_reports.read_stamp(tree.path))


@dataclass(frozen=True)
class Seen:
    """What this pass read of one tree. None for `dirty` or `idle` means the question
    could not be answered, and an unanswered question keeps the tree -- except `idle` on
    a `stillborn` tree, where no transcript is what never starting looks like."""

    dirty: bool | None
    idle: float | None
    stillborn: bool = False
    # `holds_nothing`: no commit of its own, so it needs no PR, but must still be quiet.
    empty: bool = False


def verdict(
    tree: Tree,
    checkout: Path,
    seen: Seen,
    merged: dict[str, str],
    abandoned: dict[str, str] | None = None,
) -> str:
    """`""` when the tree may be reaped, else why it is kept. A `stillborn` tree needs no
    merged PR, because no commit of it is anywhere but on origin.

    `abandoned` is the closed-unmerged heads, handed in only for a `dispatched` tree: a
    fixer's PR closed at the tree's `HEAD` is work given up, and every commit of it is
    still on GitHub under the PR, so the tree holds nothing but its `.venv`."""
    held = _held(tree, checkout, seen)
    if held or seen.stillborn or seen.empty:
        return held
    return _unlanded(tree, merged, abandoned)


def _held(tree: Tree, checkout: Path, seen: Seen) -> str:
    """Why `tree` is kept whatever became of its PR; `""` when nothing holds it."""
    if wt.same_dir(tree.path, checkout) or wt.tier_of(tree.path) is None:
        return "not a session worktree"
    if tree.locked:
        return "locked -- a session is using it"
    idle = seen.idle
    if not (seen.stillborn and idle is None) and (idle is None or idle < QUIET_HOURS * 3600):
        return f"a session wrote in it within {QUIET_HOURS}h, or the store could not be read"
    if seen.dirty is None:
        return "its status could not be read"
    if seen.dirty:
        return DIRTY
    if not tree.branch:
        return "detached HEAD"
    return ""


def _unlanded(tree: Tree, merged: dict[str, str], abandoned: dict[str, str] | None) -> str:
    """Why `tree`'s work is not known to be off it; `""` when its PR merged or was
    given up at its `HEAD`."""
    if tree.branch not in merged:
        if abandoned and abandoned.get(tree.branch) == tree.head:
            return ""
        return f"no merged PR for {tree.branch}"
    if merged[tree.branch] != tree.head:
        return "HEAD is not the head its PR merged"
    return ""


def running_stacks(tree: Tree, checkout: Path, run: Run) -> list[str]:
    """The compose projects running from `tree` that `down_stack` would leave up.

    Every project but the tree's own: a name of any other standing is not the throwaway
    copy this reap exists to remove, and an engine that cannot answer is running nothing.
    The engine's path is read as Windows spells it, which also reads a forward slash:
    the label is the engine's spelling, and `Path` on POSIX keeps a backslash in the name.
    """
    listed = run(RUNNING_STACKS)
    if listed.returncode != 0:
        return []
    own = compose_name(tree.path)
    here = tree.path.as_posix().lower().rstrip("/")
    found: set[str] = set()
    for line in (listed.stdout or "").splitlines():
        name, _, where = line.partition("\t")
        where = PureWindowsPath(where.strip()).as_posix().lower().rstrip("/")
        if name and (where == here or where.startswith(f"{here}/")):
            found.add(name)
    return sorted(found - ({own} if own and own != checkout.name else set()))


def down_stack(tree: Tree, checkout: Path, run: Run) -> str:
    """Tear down the tree's own compose project. `""` when done or there is none.

    `ENGINE_DOWN` when Docker's engine could not be reached -- its error says so, or it
    cannot answer `ENGINE_PROBE` either -- before the tree is touched, so a kept tree is
    kept whole. A name equal to the checkout's is the static checkout's stack and is
    never downed.
    """
    name = compose_name(tree.path)
    if not name or name == checkout.name:
        return ""
    down = run(["docker", "compose", "-p", name, "down", "-v"])
    if down.returncode == 0:
        return ""
    said = f"{down.stderr or ''}\n{down.stdout or ''}"
    if box_teardown.engine_unreachable(said) or run(ENGINE_PROBE).returncode != 0:
        return ENGINE_DOWN
    return f"compose down -p {name} failed: {(down.stderr or '').strip()[-200:]}"


def reap(
    tree: Tree,
    checkout: Path,
    run: Run,
    noise: Sequence[str] = (),
    remove: Remove | None = None,
) -> str:
    """Tear the tree's stack down and remove the tree. `""` on success, else the error.

    `noise` is cleared first -- generated files deleted, line-ending-only changes checked
    out -- so the removal needs no `--force`, and git still refuses anything else. A
    refusal from the filesystem rather than from git is finished with `remove`; one whose
    directory is gone by then -- delete-pending when git asked, released since -- has
    nothing left to finish, and only the registration is pruned (ad9e1a06).
    """
    error = down_stack(tree, checkout, run)
    if error:
        return error
    for path in noise:
        if path in GENERATED:
            (tree.path / path).unlink(missing_ok=True)
        else:
            run(["git", "-C", str(tree.path), "checkout", "--", path])
    removed = run(["git", "-C", str(checkout), "worktree", "remove", str(tree.path)])
    if removed.returncode == 0:
        return ""
    said = (removed.stderr or "").strip()[-200:]
    finished = box_teardown.finish_refused_removal(
        tree.path,
        said,
        lambda: run(["git", "-C", str(checkout), "worktree", "prune"]),
        remove or box_teardown.force_remove_box,
    )
    if finished is None:
        return f"git worktree remove refused: {said}"
    return (
        f"git worktree remove refused ({said}), and finishing it failed: {finished}"
        if finished
        else ""
    )


def discard(
    tree: Tree, checkout: Path, run: Run, remove: Remove = box_teardown.force_remove_box
) -> str:
    """Remove a tree git never finished cutting: `""` on success, else the error. `--force`
    twice, for its lock. What git could not delete is finished with `remove`, and unlocked
    then, since a prune passes over a locked record."""
    git = ["git", "-C", str(checkout), "worktree"]
    if run([*git, "remove", "--force", "--force", str(tree.path)]).returncode == 0:
        return ""
    error = remove(tree.path)[0] if tree.path.exists() else ""
    if error:
        return f"git worktree remove refused, and finishing it failed: {error}"
    run([*git, "unlock", str(tree.path)])
    run([*git, "prune"])
    return ""


def admin_only(path: Path) -> str:
    """Why only an administrator can finish removing `path`, or "" when that is not why.

    Asked only after a removal failed, and never of an elevated pass: one of those that
    still fails has hit something else. The command removes the whole directory, since
    everything this process could delete is already gone.
    """
    if wt_profile.is_elevated() or not path.exists():
        return ""
    locked = box_teardown.unopenable(path)
    if not locked:
        return ""
    more = f" (+{len(locked) - 1} more)" if len(locked) > 1 else ""
    command = (
        f"Remove-Item -LiteralPath '{path}' -Recurse -Force"
        if sys.platform == "win32"
        else f"sudo rm -rf '{path}'"
    )
    return (
        f"only an administrator can remove it -- an elevated process left {locked[0]}{more} "
        f"that this unelevated pass may not open; from an elevated shell run: {command}"
    )


def husks(checkout: Path, listed: Sequence[Tree]) -> list[Path]:
    """Directories in the checkout's own tier that a removal died partway through.

    No `.git` entry and no registration: git has already let go of it, so nothing in it
    is a commit, and no `git worktree remove` can succeed on it again.
    """
    root = wt.default_root(checkout)
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return []
    return [
        path
        for path in entries
        if path.is_dir()
        and not (path / ".git").exists()
        and not any(wt.same_dir(path, tree.path) for tree in listed)
    ]


def sweep_husks(
    checkout: Path,
    listed: Sequence[Tree],
    apply: bool,
    say: Callable[[str], None],
    idle: Callable[[Path], float | None],
    remove: Remove | None = None,
) -> int:
    """Remove (with `apply`) every quiet husk of one checkout. The count that failed."""
    failures = 0
    for path in husks(checkout, listed):
        quiet = idle(path)
        if quiet is None or quiet < QUIET_HOURS * 3600:
            continue
        label = f"session tree {checkout.name}:{path.name}"
        if not apply:
            say(f"{label}: a husk a removal left behind -- would remove")
            continue
        if box_teardown.stood_in(path):
            say(f"{label}: a husk a removal left behind, but {UNLISTED} still in it -- kept")
            continue
        error, _notes = (remove or box_teardown.force_remove_box)(path)
        why = admin_only(path) if error else ""
        if why:
            say(f"{label}: {why}")
        elif error:
            failures += 1
            say(f"{label}: {HUSK_REFUSED}: {error}")
        else:
            say(f"{label}: a husk a removal left behind -- removed")
    return failures


def _cli(
    argv: Sequence[str], *_args: object, **_kwargs: object
) -> subprocess.CompletedProcess[str]:
    """A `subprocess.run`-shaped runner for `bg_sessions`, bounded by `PROBE_TIMEOUT`."""
    return sweep.run_bounded(list(argv), PROBE_TIMEOUT)


def agent_sessions() -> list[dict] | None:
    """Every Claude Code session on this machine, with its working directory; None when
    `claude agents` did not answer in `PROBE_TIMEOUT`, which says nothing about a tree."""
    answered: list[subprocess.CompletedProcess[str]] = []

    def run(
        argv: Sequence[str], *args: object, **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        answered.append(_cli(argv, *args, **kwargs))
        return answered[-1]

    rows = bg_sessions.listed(run)
    return None if answered and answered[-1].returncode == sweep.TIMED_OUT else rows


class Listing:
    """`agent_sessions`, asked at most once per checkout, and only when a tree would go."""

    def __init__(self) -> None:
        self._rows: list[dict] | None = None
        self._asked = False

    def __call__(self) -> list[dict] | None:
        if not self._asked:
            self._rows, self._asked = agent_sessions(), True
        return self._rows


def occupied(path: Path, sessions: list[dict] | None, apply: bool) -> str:
    """Why a session keeps `path`, or "" when none stands in it any more.

    With `apply`, a finished background fixer in it is stopped (`box_teardown.vacate`);
    without, it is one the reap would stop, and does not hold the tree either. Then the
    directory itself is asked (`box_teardown.stood_in`), for what `claude agents` never
    lists -- another agent's CLI, a shell -- unless such a fixer is what stands there.
    """
    inside: list[dict] = []
    if sessions is None:
        return f"`claude agents` did not answer in {PROBE_TIMEOUT:g}s, so a session may stand in it"
    if apply:
        occupants, _stopped = box_teardown.vacate(path, sessions, run=_cli)
    else:
        inside = [row for row in bg_sessions.in_tree(sessions, path) if bg_sessions.alive(row)]
        occupants = [
            f"{row.get('kind', '?')} session {row.get('id') or '?'} "
            f"({row.get('status') or row.get('state') or '?'})"
            for row in inside
            if not bg_sessions.stoppable(row)
        ]
    if not occupants and not inside and box_teardown.stood_in(path):
        occupants = [UNLISTED]
    return f"{', '.join(occupants)} still in it" if occupants else ""


def _run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    """`argv` bounded with its whole tree (`sweep.run_bounded`): a `docker compose` here
    runs the compose plugin as a child holding the pipes, which `subprocess.run(timeout=)`
    would wait on past its timeout for as long as the engine is wedged
    (`worktree.compose`). A timeout or a missing program is an exit 1 saying so."""
    try:
        done = sweep.run_bounded(list(argv), 300)
    except OSError as exc:
        return subprocess.CompletedProcess(list(argv), 1, "", str(exc))
    if done.returncode == sweep.TIMED_OUT:
        return subprocess.CompletedProcess(list(argv), 1, done.stdout, done.stderr)
    return done


def sweep_checkout(
    checkout: Path,
    apply: bool,
    say: Callable[[str], None],
    run: Run = _run,
    gh_for: Callable[[Path], Run] = sweep.gh_for,
    idle: Callable[[Path], float | None] = idle_seconds,
) -> int:
    """Assess (and with `apply`, reap) every session tree and husk of one checkout.
    The count of failures.

    One `gh` listing per checkout, not per tree: the pass runs every few minutes. Only a
    quiet, clean tree the listing does not name costs a call of its own. Likewise
    one `claude agents` (`Listing`), and only once a tree would go.
    """
    listed = run(["git", "-C", str(checkout), "worktree", "list", "--porcelain"])
    if listed.returncode != 0:
        return 0  # not a git checkout: nothing to assess
    every = parse_trees(listed.stdout)
    failures = sweep_husks(checkout, every, apply, say, idle)
    trees = [t for t in every if wt.tier_of(t.path) is not None]
    if not trees:
        return failures
    fields = "headRefName,headRefOid"
    prs = gh_for(checkout)(
        "pr", "list", "--state", "merged", "--limit", str(MERGED_LOOKBACK), "--json", fields
    )
    if prs.returncode != 0:
        say(f"session trees in {checkout.name}: merged PRs could not be read -- all kept")
        return failures
    merged = merged_heads(prs.stdout)
    sent = {t.path for t in trees if t.branch and t.branch not in merged and dispatched(t)}
    closed = _closed(checkout, gh_for, say) if sent else {}
    one = _Sweep(checkout, apply, say, run, merged, Listing(), gh_for(checkout))
    for tree in trees:
        failures += one.tree(tree, idle(tree.path), closed if tree.path in sent else None)
    return failures


@dataclass
class _Sweep:
    """One checkout's pass over its session trees, a tree at a time. `allowance` is the
    stillborn trees still to be reaped this pass (`STILLBORN_PER_PASS`)."""

    checkout: Path
    apply: bool
    say: Callable[[str], None]
    run: Run
    merged: dict[str, str]
    sessions: Callable[[], list[dict] | None]
    gh: Run
    allowance: int = STILLBORN_PER_PASS

    def tree(self, tree: Tree, idle: float | None, given_up: dict[str, str] | None) -> int:
        """Assess (and with `apply`, reap) `tree`. 1 for a failed reap, else 0."""
        found = changes(tree.path, self.run)
        work, noise = found if found is not None else ([], [])
        label = f"session tree {self.checkout.name}:{wt.label(tree.path)}"
        if tree.lock == INITIALIZING:
            return self.half_cut(tree, label, idle, work)
        unborn = self.allowance > 0 and stillborn(tree, self.run)
        empty = not unborn and self.empty(tree)
        seen = Seen(None if found is None else bool(work), idle, unborn, empty)
        kept = verdict(tree, self.checkout, seen, self.merged, given_up)
        if kept == DIRTY:
            self.unsaved(tree, label, idle, work)
            return 0
        if kept and not self.landed(tree, label, seen):
            return 0
        reason = LANDED_SAID if kept else EMPTY_SAID if empty else self.reason(tree, unborn)
        if stacks := running_stacks(tree, self.checkout, self.run):
            self.say(f"{label}: {reason}, but {', '.join(stacks)} runs from it -- kept")
            return 0
        if standing := occupied(tree.path, self.sessions(), self.apply):
            self.say(f"{label}: {reason}, but {standing} -- kept")
            return 0
        self.allowance -= unborn or empty
        if not self.apply:
            self.say(f"{label}: {reason} at this HEAD -- would reap")
            return 0
        error = reap(tree, self.checkout, self.run, noise)
        line, failed = reap_outcome(tree.path, error, reason)
        self.say(f"{label}: {line}")
        return int(failed)

    def empty(self, tree: Tree) -> bool:
        """Whether `tree` holds no commit of its own, asked while the allowance lasts.

        A branch a merged PR names at another head is no reason to skip the question:
        a session that landed its PR and moved back onto origin's commit holds nothing,
        and no PR will ever name that HEAD (six such trees on desktop-900mt6f, the
        oldest 462 hours quiet, at #1192's QA). Only a tree the merged path already
        lets go is spared the question and the allowance."""
        return (
            self.allowance > 0
            and self.merged.get(tree.branch) != tree.head
            and holds_nothing(tree, self.run)
        )

    def half_cut(self, tree: Tree, label: str, idle: float | None, work: list[str]) -> int:
        """Assess (and with `apply`, remove) a tree git left locked `initializing`. The
        files of one no session ever spoke in are git's own unfinished checkout, not work."""
        if idle is None or idle < QUIET_HOURS * 3600:
            return 0
        if not on_origin(tree, self.run) or (work and spoken_in(tree.path)):
            self.unsaved(tree, label, idle, work)
            return 0
        if standing := occupied(tree.path, self.sessions(), self.apply):
            self.say(f"{label}: {HALF_CUT_SAID}, but {standing} -- kept")
            return 0
        if not self.apply:
            self.say(f"{label}: {HALF_CUT_SAID} -- would remove")
            return 0
        error = discard(tree, self.checkout, self.run)
        if not error:
            self.say(f"{label}: {HALF_CUT_SAID} -- removed")
            return 0
        line, failed = reap_outcome(tree.path, error)
        self.say(f"{label}: {line}")
        return int(failed)

    def unsaved(self, tree: Tree, label: str, idle: float | None, work: list[str]) -> None:
        """Name a kept tree with work in it that neither a session nor an edit has touched
        for `STRANDED_HOURS`, for `fix_stranded.py` to file."""
        quiet = 0.0 if idle is None else min(idle, touched_seconds(tree.path, work))
        if quiet < STRANDED_HOURS * 3600 or self.elsewhere(tree, label):
            return
        if standing := occupied(tree.path, self.sessions(), apply=False):
            self.say(f"{label}: it holds work saved nowhere else, but {standing} -- kept")
        else:
            self.say(f"{label}: {UNSAVED_SAID}: {tree.path}")

    def landed(self, tree: Tree, label: str, seen: Seen) -> bool:
        """Whether a tree the listings keep landed after all. GitHub is asked only of one
        nothing else keeps: quiet, clean, unlocked and on a branch. Any other is the
        ordinary case, which the artifact does not name."""
        if _held(tree, self.checkout, seen):
            return False
        holding = pr_holding(tree, self.gh)
        if holding != MERGED:
            self.unlanded(tree, label, seen.idle, holding)
        return holding == MERGED

    def unlanded(self, tree: Tree, label: str, idle: float | None, holding: str) -> None:
        """Name a kept tree whose commits no PR holds, once it is `STRANDED_HOURS` quiet.

        A question nobody answered is said too: `fix_stranded.py` retires a row the report
        stopped naming, and a silent outage would retire it and file it again. A tree with
        no commit of its own only waits for its turn in the allowance, so it is not named."""
        if holding == OPEN or idle is None or idle < STRANDED_HOURS * 3600:
            return
        if stillborn(tree, self.run) or holds_nothing(tree, self.run):
            return
        if self.elsewhere(tree, label):
            return
        if holding == UNASKED:
            self.say(f"{label}: GitHub did not say which PR holds its commits -- kept")
        elif standing := occupied(tree.path, self.sessions(), apply=False):
            self.say(f"{label}: no PR holds its commits, but {standing} -- kept")
        else:
            self.say(f"{label}: {STRANDED_SAID}: {tree.path}")

    def elsewhere(self, tree: Tree, label: str) -> bool:
        """Whether another PC went on with `tree`'s session, which is said, and is why it
        is not named as work to rescue. An answer that may change by the next pass ends in
        `-- kept`, which `fix_stranded.unjudged` reads as no verdict."""
        gone = carried_sessions.gone_on(tree.path)
        if gone is None:
            return False
        settled = gone.kind in (carried_sessions.OLDER, carried_sessions.BESIDE)
        self.say(f"{label}: {gone.text} -- {'left to agent-terminal' if settled else 'kept'}")
        return True

    def reason(self, tree: Tree, unborn: bool) -> str:
        """What the artifact says let `tree` go."""
        if unborn:
            return STILLBORN_SAID
        return MERGED_SAID if tree.branch in self.merged else ABANDONED_SAID


def _closed(checkout: Path, gh_for: Callable[[Path], Run], say: Callable[[str], None]) -> dict:
    """`closed_heads` of `checkout`'s repository; nothing, said, when they cannot be read,
    which keeps every tree that only a closed PR would let go."""
    fields = "headRefName,headRefOid,state"
    prs = gh_for(checkout)(
        "pr", "list", "--state", "closed", "--limit", str(MERGED_LOOKBACK), "--json", fields
    )
    if prs.returncode != 0:
        say(f"session trees in {checkout.name}: closed PRs could not be read -- those kept")
        return {}
    return closed_heads(prs.stdout)


def reap_outcome(path: Path, error: str, reason: str = MERGED_SAID) -> tuple[str, bool]:
    """What a reap's `error` reads as in the artifact, and whether it is a failure.

    Two refusals keep the tree without counting one, because no fixer can act on
    either and the scheduled job going red sends one anyway: a stopped Docker engine
    (`ENGINE_DOWN`; the next pass with it up reaps the tree whole), and a directory only
    an administrator may delete (`admin_only`).
    """
    if not error:
        return f"{reason} at this HEAD -- reaped", False
    if error == ENGINE_DOWN:
        return error, False
    why = admin_only(path)
    if why:
        return why, False
    return f"{REAP_REFUSED}: {error}", True


def sweep_root(root: Path, apply: bool, say: Callable[[str], None]) -> int:
    """Every registered checkout under the projects root `root`. The count of trees that
    failed to reap. The names are the project registry's.
    """
    try:
        names = sweep.managed(project_registry.all_projects())
    except project_registry.RegistryError:
        return 0
    return sum(sweep_checkout(root / name, apply, say) for name in names)
