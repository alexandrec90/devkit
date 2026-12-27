#!/usr/bin/env python3
"""Adopt a devkit release in a consuming project, as one reviewable change.

A devkit upgrade moves four things that describe one upstream revision: the
vendored files, the `DEVKIT_VERSION` stamp, the `rev:` in the project's
`.pre-commit-config.yaml`, and the `ref:` in its PR gate. `sync-devkit.py --pull`
now moves all four atomically or refuses; this script is what puts the result on
its own branch and into its own PR.

**It is deliberately not part of shipping.** A harness upgrade is dozens of files
of upstream churn, and folding it into `/ship` or `sweep --ship` would mix it into
whatever change was actually being shipped -- which is how a consumer ended up with
an unfinished upgrade buried in 364 uncommitted files, discovered only when its own
commit gate refused. An upgrade is its own operation with its own diff.

**It runs in an ephemeral box, never in the static checkout.** That is the design,
and it is what makes the rest of this file short.

This script used to inspect the target checkout and refuse what it did not like: a
dirty tree, a task branch, an unfinished upgrade, an upgrade branch whose PR had
merged, one whose work had reached the base another way. Five predicates, three of
them added one bug report at a time, and every one of them a state a human then had
to clear by hand before the tool would run again. It was a treadmill: each fix taught
the script about one more state, and the next state was already waiting.

They are gone, and not by being made permissive. `upgrade_one` cuts a worktree off
`origin/<default>` and works there, and a worktree younger than the run **cannot be
dirty, cannot be parked on a branch, and cannot be behind**. devkit's own CLAUDE.md
had the answer the whole time -- "a box cut fresh off `origin/<default>` and destroyed
at the end cannot reach any of them". The refusals were never wrong; they answered a
question this no longer has to ask.

The test for whether a refusal belongs here at all: it must not be fixable by tidying
a checkout. Exactly one survives -- `unreleased_adoption`.

**It only ever moves a project forward.** A consumer that vendored a release this
checkout has no tag for -- the normal state of the hours around a release, when the
adoption lands before the tag does -- is refused rather than pulled back to the
older one; see `unreleased_adoption`.

**And "is it current" is asked of `origin/<default>`, not of the checkout.** That is
the one question worth answering before spending a box, and on a scheduled run it is
the answer for every project. Asking the ref means it needs nothing tidied first and
cannot be misled by a checkout parked on a branch -- which it repeatedly was, in both
directions.

`--all` upgrades every checkout in the workspace that has actually vendored devkit,
one PR each -- the release is one upstream revision, so adopting it everywhere is
one operation. Each project is still upgraded on its own terms: a refusal in one
does not stop the others, and the exit code reports the worst outcome.

Which consumers is the positional, comma-delimited; `--all` is what the unattended
callers use.

Safe to run unattended, which is the point: `scripts/install-upgrade-schedule.py`
registers exactly that.

Every refusal and failure is written to `logs/upgrade.log` in the devkit checkout,
overwritten per run and emptied when a run is clean. A `--all` interleaves several
checkouts' output in one terminal, which is the shape of output that scrolls away
before it is read.

Pure and stdlib-only; every decision is an importable function tested in
`tests/test_upgrade_project.py`.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "hooks"))
import dashboard_switch
import harness_events
import job_claims
import policy_runtime
import precommit_store
import project_registry
from adoption_prs import (
    UPGRADE_SLUG,
    close_superseded,
    open_adoption_pr,
    upgrade_branch_stem,
    upgrade_slug,
)
import release
import sweep
import task_branch as tb
import template_refresh
import temproot_wiring
import worktree
from worktree_env import SKIP_PROVISION_VAR

REPO_ROOT = Path(__file__).resolve().parents[1]
# devkit's own `scripts/`, resolved from this file rather than from `REPO_ROOT`:
# that one is the artifact root, and the tests point it at a temporary directory.
SCRIPTS_DIR = Path(__file__).resolve().parent
SYNC_SCRIPT = "scripts/sync-devkit.py"

# Where this run's refusals and failures are written, relative to the devkit checkout
# (`logs/` is gitignored). An upgrade run spans several checkouts and its output is
# interleaved; the terminal gets a status line and this path, per the failure-artifact
# rule in `.claude/rules/engineering.md`.
ARTIFACT = Path("logs") / "upgrade.log"

# How many times `--pull` may be re-run before the disagreement is the bug -- see
# `pull_to_fixpoint`. Two is the honest ceiling; the third only ever proves it.
MAX_PULL_PASSES = 3

# What `sync-devkit.pull_refusal` says of a source with no tag at HEAD.
MISREAD_TAG = "HEAD is not tagged"

# The per-project files an upgrade moves besides the MANIFEST itself. Shown in the
# dry run so the plan names them; the commit stages with `add -A`, which is exact
# rather than lax because `refusal()` guarantees a clean tree beforehand.
UPGRADE_PATHS: tuple[str, ...] = (
    "DEVKIT_VERSION",
    "DEVKIT_FILES.json",
    ".pre-commit-config.yaml",
    ".github/workflows/pr-gate.yml",
)


# Why `--all` passes over a checkout. Skips are not failures: a workspace holds
# things that are not consumers, and one of them is devkit itself.
SKIP_SOURCE = "is the devkit checkout this run pulls from"
SKIP_UNADOPTED = "has no DEVKIT_VERSION -- it has never vendored devkit"
# This PC's `devkit.onHold` list (`worktree.on_hold_projects`). A paused project is not
# upgraded by the nightly `--all`: the box it would cut has no session to ship it and
# no reviewer to merge it, so it sits holding a vendored bump until something calls it
# stranded. Naming the project explicitly still upgrades it -- the skip is for the
# unattended pass, not a lock.
SKIP_ON_HOLD = (
    "is on hold (`devkit.onHold` in .devkit-machine.json) -- name it explicitly to upgrade it"
)
# A checkout with no `origin` (`new-project.py --no-remote`, d2r_relay): an adoption is
# a box cut off `origin/HEAD` and shipped as a PR, and neither exists here, so cutting
# one failed the whole nightly run (27544189). Publishing is the owner's choice; once
# `origin` exists the checkout is upgraded like any other.
SKIP_UNPUBLISHED = (
    "has no origin remote -- an adoption is a PR, and there is nothing to open one on"
)
# A checkout whose `origin` exists but names no default branch -- no `origin/HEAD`, no
# `origin/main`, no `origin/master`, as for a remote added before anything was pushed or
# one pointing at a repository that is not there. v0.11.129 (9794590a): d2r_relay's
# box could not be planned ("cannot resolve origin/HEAD ... no base branch to cut
# from"), and that one checkout made the whole release's adoption pass exit 2. It is
# upgraded like any other once its default branch is on origin.
SKIP_UNBASED = (
    "has no default branch on origin (no origin/HEAD, origin/main or origin/master) -- "
    "there is nothing to cut an adoption box from; push its default branch to adopt"
)

# How a reader is told to cut the release this run needed and could not have. Named
# here rather than spelled into each message because there are three of them, and a
# remedy that is written out three times is a remedy that will be right in two places.
# `tests/test_release_pipeline.py` holds the command against the script's own CLI.
RELEASE_TASK = "Devkit: Cut Release"
RELEASE_COMMAND = "python scripts/release-pipeline.py patch --yes"

# What `refusal()` says when devkit has nothing to adopt. A constant because
# `main()` reports it once for the whole run rather than once per project.
NO_TAG = (
    f"devkit has no release tags -- there is nothing to adopt. Cut one first: "
    f'the dispatcher\'s "{RELEASE_TASK}", or `{RELEASE_COMMAND}` (RELEASING.md)'
)

# The pseudo-name a run-level outcome carries in place of a checkout's. Parenthesised
# so `artifact_body` can tell it from a project: "retry the release" is not spelled
# `upgrade-project.py (release)`, and an artifact that says it is sends its reader to
# a command that cannot parse.
RUN_SCOPED = "(run)"
RELEASE_SCOPED = "(release)"


def project_selection(value: str | None) -> list[str]:
    """A comma-delimited checkout selection, in order, duplicates dropped."""
    if not value:
        return []
    return list(dict.fromkeys(name.strip() for name in value.split(",") if name.strip()))


@dataclass(frozen=True)
class Candidate:
    """One checkout `--all` looked at, and the three facts that decide its fate.

    `common_dir` is git's ref store for the checkout: two *linked worktrees* of one
    repo (`carameli` and `carameli-b`) share it, two clones of one remote do not.
    It is the only reliable way to tell those apart, and telling them apart is a
    correctness requirement here -- see `select_all`.
    """

    name: str
    adopts: bool = True
    is_source: bool = False
    common_dir: str = ""
    on_hold: bool = False
    published: bool = True
    based: bool = True


def select_all(candidates: list[Candidate]) -> list[tuple[str, str]]:
    """`(name, skip reason)` for each checkout, in workspace order; "" means upgrade.

    Worktree siblings are deduplicated because upgrading both would not merely be
    redundant, it would fail: they share a ref store, so the second worktree cut for
    the branch `upgrade_branch_stem` names hits one that already exists, and both PRs
    would target the same repo with the same change.

    First in workspace order claims the repo. That is arbitrary when the claimant
    turns out to be un-upgradable (dirty, or parked on a task branch), so the skip
    message points at naming the sibling explicitly -- which bypasses this entirely.
    """
    claimed: dict[str, str] = {}
    decided: list[tuple[str, str]] = []
    for candidate in candidates:
        if candidate.is_source:
            decided.append((candidate.name, SKIP_SOURCE))
            continue
        if not candidate.adopts:
            decided.append((candidate.name, SKIP_UNADOPTED))
            continue
        if candidate.on_hold:
            decided.append((candidate.name, SKIP_ON_HOLD))
            continue
        if not candidate.published:
            decided.append((candidate.name, SKIP_UNPUBLISHED))
            continue
        if not candidate.based:
            decided.append((candidate.name, SKIP_UNBASED))
            continue
        # No key means git would not say; treat the checkout as its own store
        # rather than merging every unknown into one bucket.
        key = candidate.common_dir or f"?{candidate.name}"
        first = claimed.get(key)
        if first:
            decided.append(
                (
                    candidate.name,
                    f"shares a repo with {first}; upgrade it there, or name this one explicitly",
                )
            )
            continue
        claimed[key] = candidate.name
        decided.append((candidate.name, ""))
    return decided


def candidates_for(
    root: Path, names: list[str], devkit: Path, on_hold: Iterable[str] = ()
) -> list[Candidate]:
    """Inspect each checkout just enough to feed `select_all`.

    Ordered cheapest first, and the order matters: the origin and ref-store lookups
    shell out to git, so they never run for devkit itself, for a directory that was
    never a consumer, or for a project on hold.
    """
    paused = frozenset(on_hold)
    return [candidate_at(root / name, name, devkit, name in paused) for name in names]


def candidate_at(path: Path, name: str, devkit: Path, paused: bool) -> Candidate:
    """The one `Candidate` for the checkout at `path`, cheapest question first."""
    if _same_path(path, devkit):
        return Candidate(name, is_source=True)
    if not (path / "DEVKIT_VERSION").is_file():
        return Candidate(name, adopts=False)
    if paused:
        return Candidate(name, on_hold=True)
    if not sweep.has_origin(path):
        return Candidate(name, published=False)
    git = sweep.git_for(path)
    if not has_base(git):
        return Candidate(name, based=False)
    return Candidate(name, common_dir=sweep.common_dir(git, path))


def has_base(git: sweep.Git) -> bool:
    """Whether `origin` names a default branch an adoption box can be cut from: the
    same question `worktree.plan_new` asks, asked before the box rather than by it
    (`SKIP_UNBASED`)."""
    return bool(tb.detect_default_branch(git, fallback=""))


def _same_path(left: Path, right: Path) -> bool:
    """Whether two paths name the same directory, symlinks and `..` resolved."""
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return False


def pending_adoption(
    project: Path,
    name: str,
    tag: str,
    root: Path | None = None,
    online: Callable[[], bool] | None = None,
) -> str:
    """Why `name` gets no box for `tag` this run, "" when it does: its adoption PR is
    open (`open_adoption_pr`, asked after closing what `tag` supersedes -- its PRs, and
    the boxes of older adoptions that never got one), or GitHub cannot be looked up
    (`online`, by default `harness_events.resolves`).

    One call from `main` rather than two, because `main`'s complexity is at the ceiling
    the structure ratchet records for it and this decision is one the loop there
    already makes -- "is the adoption for this release in flight?" -- only asked after
    the older ones stop being.

    Offline, `open_adoption_pr` fails open and reads as no PR: on 2026-11-12 a night
    without DNS cut agent-terminal a second v0.11.88 box beside its open #11, and the
    box's commit was refused by a branch policy that could not reach GitHub either
    (2e881f69). Every step after the box needs the network, so none is cut without it.
    """
    if task := awaiting_reland(sweep.git_for(project), tag):
        return (
            f"its adoption of devkit {tag} was reverted and {task} is re-landing it with "
            "the failures fixed, so no box adopts it unchanged"
        )
    if not (online or harness_events.resolves)():
        return f"GitHub cannot be looked up from this machine, so no box is cut for devkit {tag}"
    for closed in close_superseded(project, tag):
        print(f"upgrade: {name} -- closed {closed}, superseded by devkit {tag}")
    for box in discard_superseded_boxes(name, tag, root) if root else []:
        print(f"upgrade: {name} -- discarded {box}, superseded by devkit {tag}")
    pending = open_adoption_pr(project, tag)
    return f"devkit {tag} is already up for adoption in {pending}" if pending else ""


# Every adoption branch, whatever release it adopted.
ADOPTION_PREFIX = f"{tb.AUTOMATION_PREFIX}{tb.slugify(UPGRADE_SLUG)}-"


def discard_superseded_boxes(name: str, tag: str, root: Path) -> list[str]:
    """Reap `name`'s adoption boxes for releases before `tag`; the names reaped.

    `close_superseded` closes an older adoption's PR and leaves its box to reconcile.
    One that failed before opening a PR has none to close, and reconcile rightly holds a
    box whose files exist nowhere else: six such boxes (v0.11.27, v0.11.28) sat reported
    every 15 minutes after v0.11.31 replaced them. What they hold is pull output the new
    release regenerates, so it is discarded -- `force` drops uncommitted files only, and
    a plan `reap` refuses (commits not on origin, a live claim) is left standing.
    """
    current = upgrade_branch_stem(tag)
    gone: list[str] = []
    for box in worktree.read_leases(root).values():
        if box.project != name or not box.branch.startswith(ADOPTION_PREFIX):
            continue
        if box.branch.startswith(current):
            continue
        try:
            plan = worktree.plan_reap(box.name, root, force=True)
            if not plan.refusal and worktree.apply_reap(plan, root)[0]:
                gone.append(box.name)
        except worktree.WorktreeError:
            continue  # fails open: the adoption does not wait on an old box
    return gone


def commit_message(tag: str, files: int | str) -> str:
    """Subject for the upgrade commit. Names the release, because for this one
    change the version *is* the description -- unlike a swept commit, nothing here
    is a guess about content.

    `files` takes a string so the printed *plan* can say `<n>`: the count is only
    known after the pull, and printing `0` there described every real run wrongly.
    """
    return f"Adopt devkit {tag} ({files} vendored file(s))"


def pr_body(tag: str, previous: str, changed: list[str]) -> str:
    """PR body: what moved, and the one thing a reviewer has to check."""
    lines = [
        f"Adopts devkit **{tag}** (was `{previous}`), via `{SYNC_SCRIPT} --pull`.",
        "",
        "The four things that describe the vendored revision move together, so the "
        "commit-time drift gate and the PR gate now measure against the same tag:",
        "",
        "- vendored files from the `MANIFEST`",
        "- `DEVKIT_VERSION`",
        "- `.pre-commit-config.yaml` → `rev:`",
        "- `.github/workflows/pr-gate.yml` → the harness checkout `ref:`",
        "",
        "Review this as an upstream adoption, not as authored work: the file "
        "contents come from devkit and belong upstream if they are wrong.",
    ]
    if changed:
        lines += ["", f"Changed paths ({len(changed)}):", ""]
        lines += [f"- `{path}`" for path in changed[: sweep.PR_BODY_FILE_LIMIT]]
        if len(changed) > sweep.PR_BODY_FILE_LIMIT:
            lines.append(f"- …and {len(changed) - sweep.PR_BODY_FILE_LIMIT} more")
    return "\n".join(lines)


def changed_paths(git) -> list[str]:
    """Everything the pull touched.

    The box was cut from `origin/<default>` moments ago and nothing but the pull has
    run in it, so every dirty path afterwards came from the pull. That is what lets the
    commit stage with `add -A` rather than guessing at a path list -- and where the
    guarantee used to come from a refusal the operator had to satisfy, it now comes
    from how the worktree was made.
    """
    result = git("status", "--porcelain")
    return list(sweep.parse_porcelain(result.stdout if result.returncode == 0 else ""))


def version_on(git: sweep.Git, default_branch: str, path: str = "DEVKIT_VERSION") -> str:
    """`path`'s content at the tip of `origin/<default_branch>`; "" when unreadable.

    **Read from the ref, never from the working tree.** The stamp that decides whether
    a project is current is the one on the branch a PR would target, and a static
    checkout's copy is whatever branch it happens to be parked on -- which for months
    was a task branch holding an adoption that had already merged. Asking the ref costs
    one `git show`, needs no clean tree, and is right regardless of what the checkout is
    doing. It is also what makes the no-op case free: the common answer on a scheduled
    run is "already current", and proving it must not require cutting a box.
    """
    if not default_branch:
        return ""
    result = git("show", f"origin/{default_branch}:{path}")
    return result.stdout.strip() if result.returncode == 0 else ""


# Where `fix_revert` queues the re-land of a commit it reverted, by its `Commit.task`.
RELAND_TASKS = ".devkit-queue/"
RELAND_TASK = re.compile(r"reland-[0-9a-f]+\.toml")


def awaiting_reland(git: sweep.Git, tag: str) -> str:
    """The queue task on `origin/<default>` re-landing a reverted adoption of `tag`, or "".

    When `fix_revert` reverts an adoption it queues `reland-<sha>.toml`, telling a
    session to land it again *with the failures fixed*, never unchanged. The revert also
    puts the old stamp back, so to `is_current_on_remote` the project reads as never
    having adopted `tag`, and the next run adopted it again unchanged: agent-terminal's
    v0.11.111 went in as #88, was reverted as #89, and went straight back in as #90,
    byte for byte, red on the same failure (3d2e813a). The task names the reverted
    commit's subject, which `commit_message` wrote, so that is what is matched. The
    re-land restamps `tag` itself, and a newer release is adopted as usual.
    """
    default_branch = tb.detect_default_branch(git, fallback="")
    if not default_branch:
        return ""
    ref = f"origin/{default_branch}"
    listed = git("ls-tree", "--name-only", ref, "--", RELAND_TASKS)
    if listed.returncode != 0:
        return ""
    subject = f"({commit_message(tag, '').split(' (')[0]} ("
    for path in listed.stdout.split():
        if RELAND_TASK.fullmatch(Path(path).name):
            shown = git("show", f"{ref}:{path}")
            if shown.returncode == 0 and subject in shown.stdout:
                return path
    return ""


def commit_for(devkit: Path, rev: str) -> str:
    """The full commit SHA `rev` names in the devkit checkout, or "" when it names none.

    Looked up once per run, because every project in an `--all` adopts the same
    release. "" is the honest answer for a rev git cannot resolve, and `is_current`
    treats it as "cannot tell" rather than as "not current".
    """
    result = subprocess.run(
        ["git", "-C", str(devkit), "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"],
        capture_output=True,
        text=True,
        check=False,
        creationflags=sweep.NO_WINDOW,
    )
    return result.stdout.strip() if result.returncode == 0 else ""


def names_commit(stamp: str, commit: str) -> bool:
    """True when `stamp` abbreviates (or equals) the full SHA `commit`.

    A prefix test rather than an equality one because `DEVKIT_VERSION` held
    `git rev-parse --short`'s output, whose width varies with the repository, until
    `sync-devkit.git_head` stamped the full SHA; projects not pulled since keep one.

    Anything that is not a plausible SHA matches nothing -- the `<rev>-dirty` an
    `--allow-dirty` pull stamps, or the literal `unknown` -- which is the right
    answer twice over: a provisional pull corresponds to no release, so it is never
    current and always has something to adopt.
    """
    stamp = stamp.strip().lower()
    if len(stamp) < 7 or not all(char in "0123456789abcdef" for char in stamp):
        return False
    return commit.strip().lower().startswith(stamp)


def is_current_on_remote(project: Path, tag_commit: str) -> bool:
    """True when `origin/<default>` already carries the release's commit stamp.

    **The comparison has to go through the SHA.** `DEVKIT_VERSION` records the upstream
    *commit* by contract -- `sync-devkit.py --pull` writes `git_head(src)` there and the
    vendored `test_harness_version_records_a_commit` asserts a hex value -- so comparing
    that file against a tag *name* compares two things that can never be equal. This did
    exactly that once, which made the predicate false for every project forever.

    **And the stamp has to come from the ref, not from the working tree.** Reading
    `project/DEVKIT_VERSION` answers for whichever branch the checkout is parked on,
    which is a different question and was frequently a different answer -- a checkout
    left on a merged adoption branch reported the new version while `main` still had the
    old, and one left on an abandoned branch reported the reverse. The question worth
    asking is about the branch a PR would target.

    Fetches first, because `origin/<default>` is a local ref like any other and a
    checkout nobody has touched for a week has a week-old copy of it.

    Answered before any box is cut, so proving a project is up to date costs a fetch and
    a `git show`. On a scheduled run that is the answer for every project, which is what
    makes running this hourly cheap.
    """
    if not tag_commit:
        return False
    git = sweep.git_for(project)
    git("fetch", "--quiet", "origin")
    default_branch = tb.detect_default_branch(git, fallback="")
    return names_commit(version_on(git, default_branch), tag_commit)


def vendored_release(project: Path) -> str:
    """The release `project`'s receipt says its files came from; "" when unrecorded.

    Read through `sync-devkit.read_receipt_tag` rather than reparsed here. The receipt
    is that script's format, it already answers this question, and a second reader
    that disagreed even slightly would make "which release is this project on" a
    question with two answers -- the exact failure `is_current` was written to end.
    Hyphenated filename, hence the loader; `SCRIPTS_DIR` rather than `REPO_ROOT`
    because that one is a knob the tests move.
    """
    loader_dir = SCRIPTS_DIR / "precommit"
    if str(loader_dir) not in sys.path:
        sys.path.insert(0, str(loader_dir))
    # Resolved by the insert above; `scripts/precommit/` is not an importable package.
    from _loader import load_by_path

    sync = load_by_path("_sync_devkit", SCRIPTS_DIR / "sync-devkit.py")
    return sync.read_receipt_tag(project)


def manifest_paths() -> list[str]:
    """Every vendored path, read from `sync-devkit.py` rather than restated here."""
    loader_dir = SCRIPTS_DIR / "precommit"
    if str(loader_dir) not in sys.path:
        sys.path.insert(0, str(loader_dir))
    # Resolved by the insert above; `scripts/precommit/` is not an importable package.
    from _loader import load_by_path

    sync = load_by_path("_sync_devkit", SCRIPTS_DIR / "sync-devkit.py")
    # The gated tier at devkit's own layout too: an unreleased edit to a gated file is
    # as much an unreleased vendored change as one to any MANIFEST entry.
    entries = (*sync.MANIFEST, *sync.gated_source_paths())
    return [str(entry).replace("\\", "/") for entry in entries]


def unreleased_vendored_changes(devkit: Path, tag: str) -> list[str]:
    """Vendored files `origin/<default>` carries that `tag` does not; [] when none.

    **A vendored fix that is not tagged is a fix no project can run.** This script pulls
    from a worktree at the newest tag -- `source_at_tag` -- so the release is the whole
    delivery mechanism, and every hour a MANIFEST change spends untagged is an hour in
    which a consumer upgrades, reports itself current, and keeps running the old file.

    Neither end of that shows anything: devkit's CI is green because the fix is merged,
    and the consumer's is green because it matches the tag it pinned. It cost a day of
    agent turns once already -- `enforce-capped-bash.py` was inverted from a
    prove-every-call gate to a nine-command blocklist, sat on main untagged, and every
    session in the workspace went on being blocked by the version it replaced, including
    the ones that had just run this script to get the fix.

    Best-effort by design: an unreadable devkit, a missing `origin/<default>` or a
    `sync-devkit.py` that will not load all answer [] rather than failing a run whose
    real work is unaffected.
    """
    git = sweep.git_for(devkit)
    default_branch = tb.detect_default_branch(git, fallback="main")
    if not default_branch:
        return []
    result = git("diff", "--name-only", f"{tag}..origin/{default_branch}")
    if result.returncode != 0:
        return []
    try:
        vendored = set(manifest_paths())
    except Exception:
        return []
    return sorted(line.strip() for line in result.stdout.splitlines() if line.strip() in vendored)


def unreleased_line(files: list[str], tag: str) -> str:
    """The one-line warning for `unreleased_vendored_changes`; "" when there are none.

    Named, not counted: "6 files" tells the reader nothing about whether the fix they
    came for is among them, which is the only question they have.

    It names the **remedy as a thing to run**, not as a document to go and read.
    Cutting a release is one task -- `Devkit: Cut Release`, over
    `scripts/release-pipeline.py` -- and a reader told to consult `RELEASING.md`
    instead has to reconstruct by hand the ordering that pipeline already encodes.
    """
    if not files:
        return ""
    return (
        f"upgrade: devkit main carries {len(files)} vendored change(s) {tag} does not, "
        f"so this run cannot deliver them: {', '.join(files)}\n"
        f"        Cut a release to deliver them -- the dispatcher's "
        f'"{RELEASE_TASK}", or `{RELEASE_COMMAND}`. This run adopts {tag}.'
    )


def unreleased_adoption(project: Path, tags: list[str]) -> str:
    """Why this project must not be upgraded *to* `tags[0]`, or "".

    A project whose receipt names a release this devkit checkout has no tag for is
    holding something this run cannot produce, and every step after the branch would
    then run backwards: an older tree pulled over a newer one, a commit titled
    `Adopt devkit <older>`, and a PR body describing the reversal as an adoption.

    This is not a hypothetical -- it is the ordinary state of the hours around a
    release. A consumer adopts off the release branch before the tag is cut, or the
    tag exists upstream and this checkout has not fetched it, and until then the
    stamp names a commit git here cannot resolve. `is_current` answers "no" to that,
    correctly, and "not current" was being read as "stale" for want of this check.

    "" when the receipt records no tag (a pull from before it carried one, or an
    `--allow-untagged` one) and when `tags` is empty (a devkit this could not query).
    Cannot tell is not ahead -- the line `sync-devkit.stale_pin` draws, for the same
    reason: a check that fired on every project it could not read would be ignored.
    """
    vendored = vendored_release(project)
    if not tags or not vendored or vendored in tags:
        return ""
    return (
        f"vendored devkit {vendored}, which this checkout has no tag for; the newest "
        f"here is {tags[0]}. Adopting {tags[0]} would move it backwards. Fetch devkit's "
        f"tags, or cut {vendored} if it was never released (see RELEASING.md)"
    )


@contextlib.contextmanager
def source_at_tag(devkit: Path, tag: str):
    """A clean checkout of `devkit` at `tag`, as a temporary worktree.

    The devkit checkout itself is normally on a branch with uncommitted work, and
    `sync-devkit.py --pull` rightly refuses such a source -- its files are at no
    upstream revision while the stamp would claim one. A throwaway worktree at the
    tag is the source a consumer actually wants: exactly the released tree.

    Bare, and let go of on a cleanup error (d47965d9): the worktree hook would `uv sync`
    a tree that is only read, and a `.pyd` of that `.venv` still held open made the
    cleanup raise and exit the pass 1 after the release had already been cut.
    """
    with tempfile.TemporaryDirectory(prefix="devkit-", ignore_cleanup_errors=True) as tmp:
        path = Path(tmp) / tag.replace("/", "-")
        add = subprocess.run(
            ["git", "-C", str(devkit), "worktree", "add", "--detach", str(path), tag],
            capture_output=True,
            text=True,
            check=False,
            creationflags=sweep.NO_WINDOW,
            env={**os.environ, SKIP_PROVISION_VAR: "1"},
        )
        if add.returncode != 0:
            raise RuntimeError((add.stderr or add.stdout).strip())
        try:
            yield path
        finally:
            subprocess.run(
                ["git", "-C", str(devkit), "worktree", "remove", "--force", str(path)],
                capture_output=True,
                text=True,
                check=False,
                creationflags=sweep.NO_WINDOW,
            )


def run_pull(project: Path, devkit: Path) -> subprocess.CompletedProcess[str]:
    """`sync-devkit.py --pull` inside `project`, sourced from `devkit`.

    Runs the *project's own* vendored copy: it is the one whose MANIFEST describes
    what that project has, and an older copy upgrading itself is the normal case.
    """
    return subprocess.run(
        [sweep.console_python(), SYNC_SCRIPT, "--pull", "--src", str(devkit)],
        cwd=str(project),
        capture_output=True,
        text=True,
        check=False,
        creationflags=sweep.NO_WINDOW,
    )


# The puller is the script and the module its list is read from: `sync-devkit.py`
# imports `MANIFEST` from `devkit_manifest.py`, so a release that only grows the list
# changes the one file and not the other. v0.11.28 added `.claude/fixer.md` that way,
# the fixpoint read an unchanged script and stopped after one pull, and all three
# adoptions stopped on `DRIFT .claude/fixer.md` (c45826ad).
PULLER = (SYNC_SCRIPT, "scripts/devkit_manifest.py")


def puller_bytes(project: Path) -> bytes:
    """The project's vendored puller, every file of it; an absent one reads as b""."""
    parts = []
    for name in PULLER:
        try:
            parts.append((project / name).read_bytes())
        except OSError:
            parts.append(b"")
    return b"\0".join(parts)


def pull_to_fixpoint(
    project: Path,
    source: Path,
    passes: int = MAX_PULL_PASSES,
    pull: Callable[[Path, Path], subprocess.CompletedProcess[str]] | None = None,
) -> tuple[list[subprocess.CompletedProcess[str]], str]:
    """`--pull` until the puller stops changing. `(the runs, "" or a divergence)`.

    **One pull cannot adopt a release that changed the MANIFEST**, and the shortfall
    is invisible until commit time. `scripts/sync-devkit.py` is itself a MANIFEST
    entry, so the copy executing a pull is the copy that pull replaces: the list being
    copied is the *old* release's, and any path the new release added to it is not in
    it. v0.7.0 added seven entries (the Codex adapter pair, the CI contract test,
    `dependabot-automerge.yml`, ...) and retired three more; the pull reported success
    having moved 17 files and left those ten behind.

    Nothing downstream absorbed that. `git commit` runs the `devkit-drift` pre-commit
    hook, which compares against the *new* MANIFEST out of pre-commit's own clone of
    the pinned rev -- so it failed the commit, in all three consumers at once, each
    left parked on the upgrade branch holding a half-adopted release.

    So: pull, and if the pull replaced the puller, pull again with the copy now in
    place. The second pass runs the release's own MANIFEST and is where a normal
    upgrade settles. A third that still moves it means devkit and this project
    disagree about what the manifest is -- a bug to report, not a loop to widen.
    """
    runner = pull or run_pull
    runs: list[subprocess.CompletedProcess[str]] = []
    for _ in range(passes):
        before = puller_bytes(project)
        result = runner(project, source)
        runs.append(result)
        # `source_at_tag` cut the source at a tag, so this refusal is wrong: a project's
        # older puller read a git call that timed out as "no tag" (73d0dec1).
        if result.returncode != 0 and MISREAD_TAG in (result.stderr or ""):
            continue
        # Any other refused pull is the caller's to report; re-running it would only
        # refuse again, and the second refusal is not new information.
        if result.returncode != 0 or puller_bytes(project) == before:
            return runs, ""
    if runs[-1].returncode != 0:
        return runs, ""
    return runs, (
        f"{SYNC_SCRIPT} still changed after {passes} pulls -- devkit and this "
        f"project do not agree on what the MANIFEST is. Adopt by hand and report it."
    )


def commit_with_hook_retry(
    git, message: str, heal: Callable[[], list[str]] = precommit_store.heal
) -> tuple[subprocess.CompletedProcess[str], bool]:
    """`git commit`, re-staged and retried once when the commit hooks rewrote the tree.

    Half of pre-commit's hooks are *fixers*: they reformat, they mirror a directory,
    they regenerate a manifest. A fixer that changes something fails the commit with
    "files were modified by this hook", and the convention is that you stage the
    result and commit again -- carameli's `sync-codex` hook remirrored `.claude/skills/`
    and stopped an upgrade that had nothing wrong with it.

    An upgrade meets this more than most changes do, because it lands dozens of
    upstream files at once through every fixer the project runs.

    **Retried only when the tree actually changed during the failed attempt.** That is
    what separates a hook that fixed something from a gate that refused something: a
    lint error the formatter cannot fix leaves the tree exactly as it was, and
    committing over it again would just fail twice and say so twice.

    **A commit that went through is amended when it left the tree dirty.** pre-commit
    fails a hook only for rewriting a *tracked* file, so a generator that writes new
    ones passes and leaves them untracked: carameli's `sync-codex` mirrored a newly
    vendored skill into `.agents/skills/`, the adoption commit landed without it, and
    the project's `codex-sync` gate went red on the PR (38836107). The box was staged
    whole just before, so anything left afterwards is the hooks' output.

    `heal` runs first: the scheduled run is unelevated, and a pre-commit clone an
    elevated session left in the store failed data-lake's and sports_betting's commits
    before any hook ran (2026-09-28). `precommit_store` says why.
    """
    healed = precommit_store.say_healed(heal())
    if healed:
        print(f"upgrade: {healed}")
    before = _status(git)
    committed, retried = git("commit", "-m", message), False
    if committed.returncode != 0:
        if _status(git) == before:
            return committed, False
        git("add", "-A")
        committed, retried = git("commit", "-m", message), True
    if committed.returncode == 0 and _status(git):
        git("add", "-A")
        return git("commit", "--amend", "--no-edit"), True
    return committed, retried


# git's words for a push the transport lost, as opposed to one the remote or a hook
# judged: HTTP's `unable to access` (a 403 or 5xx from GitHub), a DNS miss, a dropped
# connection. The v0.11.35 adoption lost two of three consumers to a 403 a minute after
# the first push went through, and both answered again within minutes (a1edc2f7).
TRANSPORT_FAILURE = re.compile(
    r"unable to access|could not resolve host|connection (?:reset|refused|timed out)|"
    r"the remote end hung up|early EOF",
    re.I,
)
# Seconds before each further push. Once the tag exists nothing retries an adoption
# until the nightly `devkit-upgrade-projects`, so a few minutes here save a failed job.
PUSH_WAITS = (30, 120)


def said_by(done: subprocess.CompletedProcess[str]) -> str:
    """Everything a git call printed, stdout first so git's own `error:` line stays last,
    where `log-wrap.py` reads a job's cause.

    Both streams, never `stderr or stdout`: git leaves a pre-push hook's output on stdout
    and writes only `error: failed to push some refs` to stderr, which is always
    non-empty on a refusal, so the hook's reason was dropped every time (1720b7f4).
    """
    return "\n".join(part.strip() for part in (done.stdout, done.stderr) if part and part.strip())


def push_with_retry(git, branch: str, sleep=time.sleep) -> subprocess.CompletedProcess[str]:
    """`git push -u origin <branch>` past the local push gate, pushed again after each
    `PUSH_WAITS` while git says the transport failed; a remote's or a hook's refusal is
    returned at once.

    **Past the gate** (`release.push_env`) as every other unattended push goes, and for
    the same reasons: the adoption PR's CI gate is what judges it and a red there reaches
    a fixer, while a local refusal leaves no PR for anything to read. The box cannot run
    what the gate asks of it either: it has no stack and, where the checkout has no
    `.env`, no database URL, so productivity-tracker's Postgres tests fail on
    `DATABASE_URL is not set` whatever the release changed; and homelab's gate went red
    on a run that passed when the same commit was run again (1720b7f4).
    """
    env = release.push_env()
    pushed = git("push", "-u", "origin", branch, env=env)
    for wait in PUSH_WAITS:
        if pushed.returncode == 0 or not TRANSPORT_FAILURE.search(said_by(pushed)):
            return pushed
        sleep(wait)
        pushed = git("push", "-u", "origin", branch, env=env)
    return pushed


def open_pr_with_retry(gh, plan: sweep.Plan, sleep=time.sleep) -> tuple[str, bool, str]:
    """`sweep.ensure_pr`, asked again after each `PUSH_WAITS` while GitHub fails on its own
    side (`sweep.transient`). Safe to repeat: it reuses a PR an earlier try opened.

    8a1e0b41: GitHub answered HTTP 500, 502 and 503 for minutes while v0.11.101 was being
    adopted, and six pushed branches were left with no PR.
    """
    answer = sweep.ensure_pr(gh, plan)
    for wait in PUSH_WAITS:
        if not answer[2] or not sweep.transient(answer[2]):
            break
        sleep(wait)
        answer = sweep.ensure_pr(gh, plan)
    return answer


def _status(git) -> str:
    """Raw `status --porcelain`, **status codes and all**.

    Deliberately not `changed_paths`, which drops the codes: a fixer hook rewrites
    files that were already staged, so the path list is identical afterwards and only
    the code moves (`M ` -> `MM`). Comparing the parsed paths would report "nothing
    changed" for the one event this exists to detect.
    """
    result = git("status", "--porcelain")
    return result.stdout if result.returncode == 0 else ""


def verify_pull(project: Path, source: Path) -> subprocess.CompletedProcess[str]:
    """`--check` after the pull: the comparison `git commit` is about to make anyway.

    The `devkit-drift` pre-commit hook performs exactly this check, one step later and
    with no way to explain itself -- the operator sees `commit -m 'Adopt devkit ...'`
    fail with a hook id. Running it here turns that into an upgrade refusal, at the
    point where the tree that caused it is still the subject of the sentence.
    """
    return subprocess.run(
        [sweep.console_python(), SYNC_SCRIPT, "--check", "--src", str(source)],
        cwd=str(project),
        capture_output=True,
        text=True,
        check=False,
        creationflags=sweep.NO_WINDOW,
    )


def plan_lines(name: str, previous: str, tag: str, default_branch: str) -> list[str]:
    """What `upgrade_one` will do, printed first on every run and all a dry run does."""
    return [
        f"upgrade: {name} {previous or '(unstamped)'} -> {tag}",
        f"  1. worktree.py new {name} --slug {upgrade_slug(tag)!r} --auto"
        f" (fresh off origin/{default_branch})",
        f"  2. {SYNC_SCRIPT} --pull --src <devkit worktree at {tag}>  [in the box]",
        f"  3. load the vendored temp-root plugin from the project's own pytest config"
        f" ({temproot_wiring.__name__}.wire) with no `-q` in its addopts (.unquiet),"
        " and refresh an untouched earlier template"
        f" ({template_refresh.__name__}.refresh)",
        f"  4. git add {' '.join(UPGRADE_PATHS)} + the MANIFEST paths",
        f"  5. git commit -m {commit_message(tag, '<n>')!r}",
        f"  6. git push -u origin (SKIP={release.SKIP_PUSH_GATE}: CI is its gate), then gh pr create",
        "  7. leave the box; `worktree.py reconcile` reaps it when the PR merges",
    ]


@dataclass(frozen=True)
class Outcome:
    """One checkout's exit code, and the text `logs/upgrade.log` records for it.

    `upgrade_one` used to return a bare code, which served `max()` and nothing else:
    every detail went to stderr, where a multi-project run interleaves it and the
    scrollback then loses it. The artifact needs those same sentences, so they are
    carried out rather than only printed.
    """

    name: str
    code: int
    detail: str = ""


def failed_outcome(name: str, code: int, *lines: str) -> Outcome:
    """Report to stderr and to the artifact in one act, so they cannot diverge."""
    text = "\n".join(line.rstrip() for line in lines if line.strip())
    print(text, file=sys.stderr)
    return Outcome(name, code, text)


def landed_meanwhile(project: Path, tag: str, source: Path | None = None) -> str:
    """Why a refused commit or push of `tag`'s adoption is another run's success; ""
    when it is not.

    Two runs overlap -- `fix_release.py`'s `--all` once a release lands, and the
    scheduled one -- and each judges a project stale before the other has a PR. The
    other run's PR is then either still open (`open_adoption_pr`), or, under the direct
    flow, already merged a minute after it opened. Merged, its branch is the name this
    run cut too, so the branch policy refuses the commit as a retired name: on
    2026-12-02 tvshell #59 and host-scripts #33 merged at 06:10 and the overlapping run
    failed both commits at 06:11 (83ea3d07). `origin/<default>` carrying the release
    stamp says the release is adopted either way. `source` is the devkit worktree at
    `tag`, whose HEAD is the stamp; without one the merged half is not asked.
    """
    if pending := open_adoption_pr(project, tag):
        return f"devkit {tag} is already up for adoption in {pending}"
    if source is not None and is_current_on_remote(project, commit_for(source, "HEAD")):
        return f"devkit {tag} is already adopted on the default branch"
    return ""


def commit_adoption(
    name: str, project: Path, tag: str, git, message: str, source: Path | None = None
) -> Outcome | None:
    """Commit the staged adoption: None once committed, else how `upgrade_one` ends.

    A refusal is another run's success when `landed_meanwhile` says so -- the release
    is adopted, or up for adoption, and nothing here is left to do.
    """
    committed, retried = commit_with_hook_retry(git, message)
    if committed.returncode == 0:
        return None
    if done := landed_meanwhile(project, tag, source):
        print(f"upgrade: {name} -- the commit was refused, and {done}: another run did it.")
        return Outcome(name, 0)
    return failed_outcome(
        name,
        2,
        f"upgrade: {name} -- FAILED at `git commit` "
        f"({'the hooks rewrote the tree and it still failed' if retried else 'a gate refused it'})",
        said_by(committed),
    )


def push_adoption(
    name: str, project: Path, tag: str, git, branch: str, source: Path | None = None
) -> Outcome | None:
    """Push the adoption branch: None once it is pushed, else how `upgrade_one` ends.

    **A refused push with `tag`'s adoption PR already open is not a failure.** Two runs
    overlap: `fix_release.py` runs `--all` once a release lands, and the 03:00 schedule
    may already be mid-pass. Both judged host-scripts and tvshell stale before either
    opened a PR, the first opened #29 and #57 at 08:02 UTC, and the scheduled run's push
    of the same branch a few minutes later was rejected as non-fast-forward and failed
    the job (719f7002). The release is up for adoption either way, which is the answer
    `pending_adoption` gives a run that asks after the PR exists. A refusal with no such
    PR open is still the failure it was.
    """
    pushed = push_with_retry(git, branch)
    if pushed.returncode == 0:
        return None
    if done := landed_meanwhile(project, tag, source):
        print(f"upgrade: {name} -- the push was refused, and {done}: another run did it.")
        return Outcome(name, 0)
    return failed_outcome(name, 2, f"upgrade: {name} -- FAILED at `git push`", said_by(pushed))


def _update_owned_files(name: str, box: Path, source: Path) -> None:
    """The adoption's edits to files the project owns, which no pull touches.

    The plugin the pull vendored loads only from the project's own pytest config
    (7f011bf8); anything short of a whole wiring leaves the tree as it was. And a
    template is a one-shot copy, so a project that never edited its copy would keep the
    one it was generated with forever (114da279); its own edits are left alone. A project
    whose dashboard devkit serves, by the registry at the release adopted, gets its
    `[dashboard]` and `[scripts]` switches on, so its own suite holds it to its
    dashboard tests and to listing every script its dashboard's scripts page runs.
    """
    print(f"upgrade: {name} -- temp-root plugin: {temproot_wiring.wire(box)}")
    print(f"upgrade: {name} -- pytest addopts: {temproot_wiring.unquiet(box)}")
    served = dashboard_switch.served(source)
    for table in (dashboard_switch.DASHBOARD, dashboard_switch.SCRIPTS):
        switch = dashboard_switch.turn_on(box, name, served, table)
        print(f"upgrade: {name} -- {table}: {switch}")
    for line in template_refresh.refresh(box, source):
        print(f"upgrade: {name} -- {line}")


def upgrade_one(
    name: str,
    project: Path,
    tag: str,
    source: Path | None = None,
    root: Path | None = None,
    tags: list[str] | None = None,
) -> Outcome:
    """Adopt `tag` for one project, in a box: 0 done or nothing to do, 1 refused, 2 failed.

    `source` is a clean devkit worktree at `tag` to pull from. **None means dry run** --
    the plan is printed and nothing is created, which is also why the caller
    materialises that worktree: one release is one worktree however many projects adopt
    it.

    **Nothing here touches the static checkout except to read refs from it.** The
    adoption happens in an ephemeral worktree cut off `origin/<default>`, so the
    checkout can be dirty, parked on any branch, mid-rebase or months stale and this
    still runs. That is the whole point: every refusal this script used to carry
    described a state a long-lived checkout accumulates, and a box cannot accumulate
    anything -- it is younger than the run.

    The box is deliberately **left behind** on success. `worktree.py reconcile` reaps it
    when its PR merges, which is the same lifecycle every other box has; reaping here
    would destroy the only checkout the work exists in if the PR call failed.

    The exit codes are the sweep convention (1 needs a human decision, 2 something broke
    mid-flight) so `main` can take the worst across a `--all` run.
    """

    def failed(code: int, *lines: str) -> Outcome:
        return failed_outcome(name, code, *lines)

    git = sweep.git_for(project)
    default_branch = tb.detect_default_branch(git, fallback="")
    previous = version_on(git, default_branch)

    print("\n".join(plan_lines(name, previous, tag, default_branch)))
    if source is None or root is None:
        return Outcome(name, 0)

    try:
        spawn = worktree.plan_new(
            name,
            root,
            slug=upgrade_slug(tag),
            fetch=True,
            branch_prefix=tb.AUTOMATION_PREFIX,
        )
    except (worktree.WorktreeError, ValueError) as exc:
        return failed(2, f"upgrade: {name} -- could not plan a box: {exc}")
    ok, notes = worktree.apply_new(spawn, root)
    for note in notes:
        print(f"  box: {note}")
    if not ok:
        return failed(2, f"upgrade: {name} -- could not cut a box", *notes)

    box = Path(spawn.path)
    box_git = sweep.git_for(box)
    print(f"upgrade: {name} -- working in {spawn.box.name} on {spawn.box.branch}")

    # Read *in the box*, which is at `origin/<default>` by construction -- so the one
    # remaining refusal asks about the tree a PR would actually be based on, rather than
    # about whatever the checkout is parked on. `tags` comes from the caller because it
    # is the devkit checkout's tag set, and `source` is a detached worktree with none.
    if backwards := unreleased_adoption(box, tags or []):
        return failed(1, f"upgrade: {name} -- {backwards}")

    runs, divergence = pull_to_fixpoint(box, source)
    print("\n".join(run.stdout.rstrip() for run in runs).rstrip())
    pulled = runs[-1]
    if pulled.returncode != 0:
        return failed(2, f"upgrade: {name} -- the pull refused", pulled.stderr)
    if divergence:
        return failed(2, f"upgrade: {name} -- {divergence}")

    checked = verify_pull(box, source)
    if checked.returncode != 0:
        return failed(
            2,
            f"upgrade: {name} -- the pull left drift that the commit gate will reject",
            checked.stdout,
            checked.stderr,
        )

    _update_owned_files(name, box, source)

    changed = changed_paths(box_git)
    if not changed:
        # Already current. Cheap rather than free -- `main` proves this from the ref
        # before ever calling here, so reaching it means the stamp and the files
        # disagreed. The box has nothing in it, so let `reconcile` collect it.
        print(f"upgrade: {name} -- already current; {spawn.box.name} holds nothing.")
        return Outcome(name, 0)

    # Safe because the box was cut moments ago and only the pull has run in it.
    staged = box_git("add", "-A")
    if staged.returncode != 0:
        return failed(
            2, f"upgrade: {name} -- FAILED at `git add -A`", staged.stderr or staged.stdout
        )

    message = commit_message(tag, len(changed))
    if (ended := commit_adoption(name, project, tag, box_git, message, source)) is not None:
        return ended
    if (ended := push_adoption(name, project, tag, box_git, spawn.box.branch, source)) is not None:
        return ended

    # Labelled `automerge` because an upgrade PR is upstream churn the gate already
    # judges: the diff is a vendored copy of an already-released devkit tag, so a
    # green gate is the whole review. The label is what lets `reconcile --merge
    # --merge-label automerge` and the vendored workflow land it unattended.
    url, created, error = open_pr_with_retry(
        sweep.gh_for(box),
        sweep.Plan(
            pr_title=commit_message(tag, len(changed)),
            pr_body=pr_body(tag, previous, changed),
            pr_head=spawn.box.branch,
            pr_base=default_branch,
            pr_labels=(sweep.AUTOMERGE_LABEL,),
        ),
    )
    if error:
        return failed(2, f"upgrade: {name} -- {PR_FAILED}{error}")
    print(f"upgrade: PR {'opened' if created else 'already open'}: {url}")
    return Outcome(name, 0)


def adopt_claimed(
    name: str,
    project: Path,
    tag: str,
    source: Path | None = None,
    root: Path | None = None,
    tags: list[str] | None = None,
) -> Outcome:
    """`upgrade_one`, run only where no other run on this PC is adopting `tag` in `name` and
    this PC holds its claim; a clean outcome when another run or PC is, or already has.

    The claim cannot tell two runs on one PC apart: `job_claims.claim` hands a holder its
    own back, and its second box is cut as `<branch>-2`, which nothing refuses at the
    commit or the push. v0.11.173 was adopted twice in six projects that way, hours after
    the claim shipped. So a lock on this PC comes first. One that cannot be made at all is
    no evidence of another run, as in `deploy_merged.deploy_lock`.
    """
    lock = f"adopt-{name}-{tag}.lock"
    stale = job_claims.ttl_of(job_claims.ADOPT).total_seconds()
    with worktree.named_lock(project.parent, lock, 0, stale) as held:
        if not held and (worktree.boxes_root(project.parent) / lock).is_dir():
            print(f"upgrade: {name} -- another run on this PC is already adopting devkit {tag}.")
            return Outcome(name, 0)
        return _adopt_as_this_pc(name, project, tag, source, root, tags)


def _adopt_as_this_pc(
    name: str,
    project: Path,
    tag: str,
    source: Path | None,
    root: Path | None,
    tags: list[str] | None,
) -> Outcome:
    """`adopt_claimed`'s half between PCs, its lock on this one held.

    `pending_adoption` sees an adoption only once its PR is open, and a run asks it of
    every project before it adopts the first. Two PCs starting `--all` minutes apart on
    v0.11.170 each opened a PR in five projects (f6062add). The claim is a ref on the
    project's own origin, so one PC adopts at a time. A PC that wins it after the other
    finished asks again what has landed, since its run's first answer is that much older.

    The claim goes back however the adoption ends: a PR or the merged stamp answers for a
    success, and a failure is the next run's to retry, on any PC. A claim that cannot be
    made fails open, as `release-pipeline.claimed` does.
    """
    git, host = sweep.git_for(project), harness_events.host_name()
    claim_id = f"adopt-{tag}"
    attempt = job_claims.claim(git, claim_id, job_claims.ADOPT, host)
    if attempt.outcome == job_claims.LOST:
        holder = attempt.holder or "another PC"
        print(f"upgrade: {name} -- {holder} is already adopting devkit {tag}.")
        return Outcome(name, 0)
    if not attempt.won:
        print(f"upgrade: {name} -- could not claim devkit {tag} ({attempt.said}); going on")
    try:
        if landed := landed_meanwhile(project, tag, source):
            print(f"upgrade: {name} -- {landed}: another run did it.")
            return Outcome(name, 0)
        return upgrade_one(name, project, tag, source, root, tags)
    finally:
        if attempt.won:
            job_claims.release(git, claim_id, host)


def run_scoped(name: str) -> bool:
    """Is `name` a run-level pseudo-name rather than a checkout?

    By shape, not by membership of a list of two: the next pseudo-name added would
    otherwise reach the retry line, and it would do so silently -- the header is
    generated text nobody diffs, and the command it offers is only ever run by
    someone who is already dealing with a failure.
    """
    return name.startswith("(") and name.endswith(")")


def artifact_body(tag: str, dry_run: bool, outcomes: list[Outcome]) -> str:
    """The full text of `logs/upgrade.log` -- empty when nothing needs a human.

    Empty on a clean run rather than absent, so a stale artifact can never send the
    next reader after a failure that is already fixed. The header carries the command
    that re-runs the thing that failed, because the artifact is read by whoever finds
    it and not only by whoever started the run.

    **Only a checkout can be retried by name.** A run-level outcome carries a
    parenthesised pseudo-name (`(run)`, `(release)`) and belongs to no checkout, so
    feeding it to the retry line produced `upgrade-project.py (run) --yes` -- a command
    that exits 2 on its own argument, offered to the reader as the way out of a failure.
    Those outcomes state their own remedy in `detail`; the header simply omits a retry
    it cannot spell, rather than spelling one that does not run.
    """
    actionable = [outcome for outcome in outcomes if outcome.code != 0]
    if not actionable:
        return ""
    names = " ".join(outcome.name for outcome in actionable)
    retryable = [outcome.name for outcome in actionable if not run_scoped(outcome.name)]
    lines = [
        "# source: devkit scripts/upgrade-project.py",
        f"# run: adopt devkit {tag} ({'dry run' if dry_run else 'apply'})",
    ]
    if retryable:
        lines.append(f"# retry: python scripts/upgrade-project.py {','.join(retryable)} --yes")
    lines += [
        f"# unresolved: {names}",
        "",
    ]
    for outcome in actionable:
        lines.append(f"=== {outcome.name} (exit {outcome.code}) ===")
        lines.append(outcome.detail.strip() or "(no detail recorded)")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def unresolved_names(body: str) -> list[str]:
    """The names `artifact_body`'s `# unresolved:` header lists; [] for a clean artifact."""
    for line in body.splitlines():
        if line.startswith("# unresolved:"):
            return line.removeprefix("# unresolved:").split()
    return []


def owes_only_a_release(body: str) -> bool:
    """Is the one thing this artifact holds against its run the `(release)` warning?

    That is every checkout adopted, and devkit main carrying vendored changes the tag
    does not. Exit 1 is right for the run a person started (an `--all` run exits 0 on
    it, `run_code`), but not for the one
    `release-pipeline.py` starts: there it means main moved on while the release was
    being cut (#629 merged during v0.11.62's), and the next `--if-needed` run cuts the
    release it owes. Read off the artifact because the exit code alone cannot tell
    this apart from a checkout that failed with the same code.
    """
    names = unresolved_names(body)
    return bool(names) and all(name == RELEASE_SCOPED for name in names)


# How a checkout whose branch is pushed and whose PR would not open says so.
PR_FAILED = "pushed, but the PR failed: "


def waits_only_on_github(body: str) -> bool:
    """Is every checkout this artifact holds against its run a PR that GitHub's own failure
    kept from opening (an owed release aside)?

    The daily `--all` run reads a release with no open PR as still to adopt, so it retries
    each one: a GitHub outage is nothing a devkit session can fix (8a1e0b41).
    """
    sections = [s for s in re.split(r"^=== ", body, flags=re.M)[1:]]
    checkouts = [s for s in sections if not s.startswith(f"{RELEASE_SCOPED} ")]
    return bool(checkouts) and all(
        PR_FAILED in said and sweep.transient(said.split(PR_FAILED, 1)[1]) for said in checkouts
    )


def write_artifact(root: Path, body: str) -> Path | None:
    """Persist the report under `root`. Best-effort: an unwritable `logs/` is not
    itself a reason to fail an upgrade that otherwise worked."""
    path = root / ARTIFACT
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    except OSError:
        return None
    return path


def run_code(outcomes: list[Outcome], unattended: bool) -> int:
    """The run's exit code: the worst outcome's, but for an owed release when unattended.

    **The unattended pass does not own the owed release.** Exit 1 on `(release)` is a
    person's cue to cut one, and right for a run a person started. On `--all` the fix
    pass reads that same predicate every half hour and cuts the release itself
    (`fix_release.cut_release`), and files it once a wait stalls (`fix_stall`) -- so
    the scheduled run's exit 1 was a second, slower report of a job already started.
    On 2026-10-19 the 03:00 run exited 1 ninety seconds before the pass opened the
    release PR, and the ledger sent a fixer at a release that was already cut (ledger
    619cf2dd). The line still reaches `logs/upgrade.log`; only the code is spared.
    """
    counted = [o for o in outcomes if not (unattended and o.name == RELEASE_SCOPED)]
    return max((outcome.code for outcome in counted), default=0)


def _finish(tag: str, dry_run: bool, outcomes: list[Outcome], unattended: bool = False) -> int:
    """Write the artifact, then return the run's code -- `run_code` says which.

    Every exit from `main` goes through here, including the ones that never reach a
    project: "devkit has no tags" and "that checkout is not in the registry" are the
    two failures most likely to be read hours later, out of a scheduled run. The one
    exit that cannot -- argparse's own, raised from inside `parse_args` before `main`
    has anything to finish -- writes the same artifact through
    `_ReportingParser.error` instead.

    **A clean run says so, out loud.** The artifact is empty by design when nothing needs
    a human, and for a while that was the *entire* output of a successful pass: no
    failure line, no summary, a zero-byte log. Asked whether an upgrade had worked, the
    only honest answer from what it left behind was "cannot tell" -- which is the same
    evidence a run that died before writing anything leaves. One line naming the release
    closes that, and it has to come from here: by the time anyone reads the artifact the
    run is over, so `schedule_health.artifact_hint` can only report the silence.
    """
    body = artifact_body(tag, dry_run, outcomes)
    path = write_artifact(REPO_ROOT, body)
    if body and path is not None:
        print(f"upgrade: details in {ARTIFACT.as_posix()}", file=sys.stderr)
    elif not body:
        print(
            f"upgrade: clean -- every selected checkout is on devkit {tag}; "
            f"nothing needs a human, so {ARTIFACT.as_posix()} is empty."
        )
    return run_code(outcomes, unattended)


class _ReportingParser(argparse.ArgumentParser):
    """An ArgumentParser whose failures reach `logs/upgrade.log` like every other.

    `parser.error` exits 2 from inside `parse_args`, before `main` can route anything
    through `_finish` -- and under the scheduler that is the worst spelling of a
    failure this script has: `pythonw` has no stderr, so the whole record on the
    machine is a Last Result of 2 beside an artifact still saying whatever the
    previous run left. That exact signature was found on 2026-08-17 and could not be
    explained from the log, precisely because nothing owed the log anything on this
    path. `--help`'s clean exit does not come through `error()` and stays silent.
    """

    raw_argv: tuple[str, ...] = ()

    def error(self, message: str) -> NoReturn:
        detail = f"{message}\nargv: {' '.join(self.raw_argv)}"
        dry_run = "--yes" not in self.raw_argv
        write_artifact(
            REPO_ROOT,
            artifact_body("(argv never parsed)", dry_run, [Outcome("(run)", 2, detail)]),
        )
        super().error(message)


def main(argv: list[str] | None = None) -> int:
    parser = _ReportingParser(description=__doc__.splitlines()[0])
    # Optional, because `--all` names the set instead.
    parser.add_argument(
        "project",
        nargs="?",
        help="checkout name(s) to upgrade, comma-delimited, as listed in the registry",
    )
    parser.add_argument(
        "--all",
        dest="every",
        action="store_true",
        help=(
            "upgrade every checkout that has vendored devkit, one PR each. Skips "
            "devkit itself, anything that never adopted, and the second worktree of "
            "a repo already upgraded in this run"
        ),
    )
    sweep.projects_root.add_flags(parser)
    parser.add_argument(
        "--devkit", type=Path, default=REPO_ROOT, help="devkit checkout to pull from"
    )
    apply_mode = parser.add_mutually_exclusive_group()
    apply_mode.add_argument("--dry-run", dest="dry_run", action="store_true", default=True)
    apply_mode.add_argument("--yes", dest="dry_run", action="store_false")
    parser.raw_argv = tuple(sys.argv[1:] if argv is None else argv)
    args = parser.parse_args(list(parser.raw_argv))
    requested = project_selection(args.project)
    if args.every and requested:
        parser.error(f"--all upgrades every project; drop {args.project} or drop --all")
    if not args.every and not requested:
        parser.error("name one or more checkouts to upgrade, or pass --all for every adopter")

    # Refusals decided before any box is cut, and the run-level facts that outlive an
    # early exit. Carried rather than printed only, because `_finish` owes them to the
    # artifact and to the exit code -- including on the `stopped()` paths, which used
    # to replace the list with their own single outcome and so dropped the "cut a
    # release" line at exactly the moment the run had also gone wrong for a second
    # reason. Two facts, two entries; the reader gets both or neither is trustworthy.
    preflight: list[Outcome] = []

    def stopped(code: int, message: str, tag: str = "(none resolved)") -> int:
        """A run-level failure: reported once, and to the artifact like any other."""
        print(message, file=sys.stderr)
        outcomes = [*preflight, Outcome(RUN_SCOPED, code, message)]
        return _finish(tag, args.dry_run, outcomes, args.every)

    root = sweep.projects_root.from_flags(args.root)
    names = sweep.managed(project_registry.all_projects())
    unknown = [name for name in requested if name not in names]
    if unknown:
        return stopped(
            2,
            f"upgrade: {', '.join(unknown)} not in the project registry. "
            f"Known checkouts: {', '.join(names)}",
        )

    tag, tags, refusal = devkit_releases(args.devkit, fetch=unattended_apply(args))
    if refusal:
        return stopped(*refusal)

    # One lookup for the whole run: every project adopts the same release, and this is
    # what the per-project stamps are measured against.
    tag_commit = commit_for(args.devkit, tag)
    # The global git policy runtime is pinned to a release too, and goes stale on the
    # same event this run reacts to. Unattended passes only, and from the tag -- the
    # two guards are `policy_runtime`'s, with the reasons.
    preflight += policy_runtime.refresh(args.devkit, tag, args.dry_run, args.every, Outcome)

    # Said once for the run, before any box is cut: the answer is the same for every
    # project, and a reader who came here for a specific vendored fix needs to know the
    # tag does not carry it *before* reading four green adoption lines.
    #
    # **Carried into the artifact, and exit 1 with it but on `--all` (`run_code`).** It
    # once printed to stderr and stopped there, the one actionable sentence this script
    # produces that nothing could act on: the nightly pass runs under `pythonw`, whose
    # stderr goes nowhere at all, so the machine's whole record of "every consumer is
    # about to adopt a release missing the fix you merged" was an empty log saying the
    # run was clean. Exit 1 is the needs-a-human code; the human step is one task.
    if warning := unreleased_line(unreleased_vendored_changes(args.devkit, tag), tag):
        print(warning, file=sys.stderr)
        preflight.append(Outcome(RELEASE_SCOPED, 1, warning))

    scope = names if args.every else requested
    paused = worktree.on_hold_projects(root) - set(requested)
    selected = select_all(candidates_for(root, scope, args.devkit, on_hold=paused))
    todo: list[str] = []
    for name, skip in selected:
        if skip:
            # An explicitly named checkout that cannot be a target is an operator
            # error, not a skip: they asked for something this cannot do.
            if not args.every:
                return stopped(2, f"upgrade: {name} {skip}", tag)
            print(f"upgrade: {name} -- skipped, it {skip}")
        # **Read off `origin/<default>`, not off the checkout.** This is the one
        # question worth answering before spending a box on it, and on a scheduled run
        # it is the answer for every project. Asking the ref means it cannot be wrong
        # about a checkout parked on a branch, and needs nothing tidied first.
        elif is_current_on_remote(root / name, tag_commit):
            print(f"upgrade: {name} is already on devkit {tag}.")
        # Asked only of a project that is *not* current, which is the one case where
        # the answer can differ from the stamp's: the adoption exists, it is just not
        # merged yet. Skipping is right whatever is holding it up -- a red gate, a
        # review, a human -- because a second identical PR fixes none of them.
        elif pending := pending_adoption(root / name, name, tag, root):
            print(f"upgrade: {name} -- {pending}.")
        else:
            todo.append(name)

    if not todo:
        # Still written -- as an empty file when nothing needs a human, clearing
        # whatever the last run left.
        return _finish(tag, args.dry_run, preflight, args.every)

    if args.dry_run:
        outcomes = [upgrade_one(name, root / name, tag) for name in todo]
        print("\nDry run -- nothing was changed. Re-run with --yes to apply.")
        return _finish(tag, args.dry_run, preflight + outcomes, args.every)

    # One worktree for the whole run: every project adopts the same revision, and
    # it is materialised only once something is actually going to be pulled.
    try:
        with source_at_tag(args.devkit, tag) as source:
            outcomes = [adopt_claimed(name, root / name, tag, source, root, tags) for name in todo]
    except RuntimeError as exc:
        return stopped(2, f"upgrade: could not check devkit out at {tag}: {exc}", tag)
    return _finish(tag, args.dry_run, preflight + outcomes, args.every)


def release_tags(devkit: Path) -> list[str]:
    """Every devkit release tag, newest first; [] when the checkout has none.

    Split out from `latest_tag` because the *set* answers a second question the pick
    cannot: whether the release a project already vendored exists in this checkout at
    all. See `unreleased_adoption`.

    Raises `RuntimeError` with git's own words rather than answering [] when git could
    not look: on 2026-09-25 a checkout refused for dubious ownership was reported as
    "devkit has no release tags" at v0.9.1, hiding git's `safe.directory` advice.
    """
    result = subprocess.run(
        ["git", "-C", str(devkit), "tag", "--list", "--sort=-v:refname"],
        capture_output=True,
        text=True,
        check=False,
        creationflags=sweep.NO_WINDOW,
    )
    if result.returncode != 0:
        raise RuntimeError(
            (result.stderr or result.stdout).strip() or f"git exit {result.returncode}"
        )
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def latest_tag(devkit: Path) -> str | None:
    """devkit's newest release tag, or None when it has none.

    Deliberately *not* `describe --exact-match HEAD`: a consumer adopts the latest
    release, and the devkit checkout is normally sitting on a working branch. Keying
    off HEAD made this refuse with "HEAD is not tagged" almost every time it ran,
    which is noise rather than signal -- and this is meant to be safe to run on a
    schedule to prove nothing is stale. Raises as `release_tags` does.
    """
    tags = release_tags(devkit)
    return tags[0] if tags else None


def fetch_tags(devkit: Path) -> str:
    """Fetch origin's tags into `devkit`: "" when it worked, else the line saying why not.

    The unattended run's tag set was whatever the checkout last fetched. On 2026-10-09
    v0.11.55 was tagged at 02:05 and the 15:02 run still read v0.11.53 as newest, so it
    refused a project already on v0.11.55 and exited 1 asking a person to "Fetch devkit's
    tags" (0ac47914). Never raised: a failed fetch leaves the set this run read before."""
    done = subprocess.run(
        ["git", "-C", str(devkit), "fetch", "--quiet", "--tags", "origin"],
        capture_output=True,
        text=True,
        check=False,
        creationflags=sweep.NO_WINDOW,
    )
    if done.returncode == 0:
        return ""
    said = " ".join((done.stderr or done.stdout or "").split()) or f"git exit {done.returncode}"
    return f"upgrade: could not fetch devkit's tags, reading the ones here: {said}"


def unattended_apply(args: argparse.Namespace) -> bool:
    """The scheduled `--all --yes` pass. Only it fetches devkit's tags (`fetch_tags`): a
    person's run reads the checkout they are looking at."""
    return bool(args.every and not args.dry_run)


def devkit_releases(
    devkit: Path, fetch: bool = False
) -> tuple[str, list[str], tuple[int, str] | None]:
    """The release this run adopts, the whole tag set, and a refusal for `stopped`.

    With `fetch`, origin's tags are fetched first and a failed fetch is said, not raised.

    The set is for the projects *ahead* of this checkout; `upgrade_one` cannot read it,
    since it only has the box. Exit 2 when git cannot read the tags -- nothing is known
    about devkit's releases, and git's own message is the remedy -- and 1 when there
    are none, said once for the run: with --all it is the same fact every time. The
    first read already stops a checkout git refuses, so the set may degrade to [],
    which `unreleased_adoption` reads as "cannot tell" rather than "ahead".
    """
    if fetch and (said := fetch_tags(devkit)):
        print(said, file=sys.stderr)
    try:
        tag = latest_tag(devkit)
    except RuntimeError as exc:
        return "", [], (2, f"upgrade: could not read devkit's release tags: {exc}")
    if not tag:
        return "", [], (1, f"upgrade: {NO_TAG}")
    try:
        return tag, release_tags(devkit), None
    except RuntimeError:
        return tag, [], None


if __name__ == "__main__":
    sys.exit(main())
