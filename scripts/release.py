#!/usr/bin/env python3
"""Cut a devkit release: bump the fallback ref, commit, tag, push -- in that order.

`RELEASING.md` documents this as a five-step manual checklist, and the ordering in
steps 3-5 is the whole point: `FALLBACK_DEVKIT_REF` must be bumped **and committed
before** the tag exists, or `test_fallback_devkit_ref_tracks_the_newest_tag` is
permanently red -- it compares the constant against `git describe --tags`, so a tag
that lands while the constant still names the previous release passes nothing and
breaks every project generated afterwards.

That ordering constraint is exactly why "tag every merge to main" is the wrong
automation: a merge commit has no opportunity to bump the constant first. So this
runs as a deliberate release step instead, doing the checklist in order, and the
`.github/workflows/release.yml` job is a thin trigger over it.

Why a consumer cares at all: an untagged devkit is one no project can pin, and
`sync-devkit.py --pull` now refuses to vendor from one. Cutting releases promptly
is what keeps that guard from becoming an obstacle.

Pure and stdlib-only; the decisions are importable and tested in
`tests/test_release.py`.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path

# What `prepare` and the branch-lifecycle helpers below spawn through. They take the
# caller's runner rather than this module's `_git`: their caller is
# `release-pipeline.py`, which targets a devkit path given on its command line rather
# than this file's `REPO_ROOT`, and whose single spawn site carries the console
# discipline the console-less nightly job needs. Called with the command alone, except
# for `prepare`'s worktree add and push, which also pass `env=` (`unprovisioned_env`,
# `push_env`).
GitRunner = Callable[..., subprocess.CompletedProcess[str]]

# The pre-push hook the release push skips, as `ship_intent.SKIP_PUSH_GATE` does for
# every other push the fix pass makes. The gate that judges a release is CI's on its
# PR: `release-pipeline.py` waits for it and merges only when the expected fallback red
# is its sole failure, with the artifact downloaded. The local run of the same suite
# added nothing that one does not -- except a way to stop the release with no evidence:
# v0.11.26 and v0.11.31 were each refused by a local red that reproduced on no rerun of
# the same commit, and the failing test died with the throwaway worktree.
SKIP_PUSH_GATE = "devkit-push-gate"

# What tells the global `post-checkout` hook to leave a new worktree unprovisioned
# (`worktree_env.SKIP_PROVISION_VAR`). See `unprovisioned_env`.
SKIP_PROVISION_VAR = "DEVKIT_SKIP_WORKTREE_PROVISION"

REPO_ROOT = Path(__file__).resolve().parents[1]

# `release-pipeline.py` imports this module, and that pipeline is reachable from the
# nightly `devkit-release` job -- whose interpreter is `pythonw.exe`, i.e. console-less,
# which is the condition that makes Windows give every console child a visible window of
# its own. Nothing here spawns on the scheduled path today (only pure helpers are
# imported), but "today" is not a property a reader can check, and the flag costs an
# interactive run nothing.
NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)

NEW_PROJECT = REPO_ROOT / "scripts" / "new-project.py"
FALLBACK_CONST = "FALLBACK_DEVKIT_REF"

# `vMAJOR.MINOR.PATCH`. Deliberately strict: the tag is what consumers pin, and a
# `0.5.3` without the `v`, or a stray suffix, produces a pin that resolves nowhere
# and a failure that surfaces in someone else's repo days later.
VERSION_RE = re.compile(r"^v\d+\.\d+\.\d+$")


def valid_version(version: str) -> bool:
    return bool(VERSION_RE.fullmatch(version))


def bump_fallback(text: str, version: str, const: str = FALLBACK_CONST) -> tuple[str, str | None]:
    """Retarget `const` in new-project.py's source to `version`.

    Returns `(new_text, previous)`; `previous` is None when the constant is absent,
    which means the file is not what this thinks it is -- a caller must treat that
    as a failure rather than releasing anyway.
    """
    pattern = re.compile(rf'^({re.escape(const)}\s*=\s*)"([^"]*)"', re.MULTILINE)
    match = pattern.search(text)
    if match is None:
        return text, None
    return pattern.sub(rf'\g<1>"{version}"', text, count=1), match.group(2)


def prepare_plan(version: str, previous: str, existing_tags: set[str]) -> tuple[list[str], str]:
    """`(steps, refusal)` for phase 1: get the fallback bump onto `main` via a PR.

    Phase 1 does **not** tag. `main` is protected -- devkit's own pre-push policy
    refuses a direct push to it -- so the bump has to travel through a PR, and a tag
    cut before that PR merges names a commit that may never land on `main` at all
    (a squash merge rewrites it). Tagging is `tag_plan` below, after the merge.

    That ordering was learned the hard way: cutting v0.5.3 pushed the tag and then
    had the branch push refused, leaving `main` briefly with a newer tag than its
    own `FALLBACK_DEVKIT_REF` -- the exact red state this constant exists to avoid.
    """
    if not valid_version(version):
        return [], f"{version!r} is not a vMAJOR.MINOR.PATCH tag"
    if version in existing_tags:
        return [], f"{version} already exists -- releases are immutable, pick the next patch"
    if previous == version:
        return [], f"{FALLBACK_CONST} already says {version}; nothing to bump"
    return (
        [
            f"set {FALLBACK_CONST} = {version!r} in scripts/new-project.py (was {previous!r})",
            f"git checkout -b {branch_for(version)}",
            f"git commit -am 'Release {version}'",
            f"git push -u origin {branch_for(version)}",
            f"gh pr create --base main --title 'Release {version}'",
            f"-> merge it, then: release.py {version} --tag",
        ],
        "",
    )


# --- what a release is cut from, and which commit its tag names -----------------
#
# A release is cut from `green` -- the branch `green-ref.py` and the fix trigger move to
# the newest default-branch commit whose gate passed -- not from main's tip. On 2026-11-26
# main stayed red for over an hour while merges each added a red, and a release cut from
# the tip could only carry that red, so none went out and five projects waited on one.
# The release branch is `green` plus the bump; it merges into main as a merge commit, so
# that exact commit -- the one `release.yml` tests and tags -- is in main's history and
# `git describe` there still finds it. Main absent a `green` is the old behaviour.
#
# Defined above `tag_plan`, whose default argument reads `MAIN` when the module is
# executed: below it, importing this module raised NameError and took the fix pass
# (fix-pass.py -> fix_release -> release-pipeline -> release) down with it.
GREEN = "origin/green"
MAIN = "origin/main"


def tag_plan(
    version: str, main_fallback: str, existing_tags: set[str], commit: str = MAIN
) -> tuple[list[str], str]:
    """`(steps, refusal)` for phase 2: tag `commit` once the bump has landed on main.

    Refuses unless `main` already carries the bump. Tagging a `main` whose constant
    still names the previous release is the failure mode in `prepare_plan`'s note,
    just reached from the other direction. `commit` is `release_commit`'s answer -- the
    bump on top of `green` -- and main's tip only where there is none.
    """
    if not valid_version(version):
        return [], f"{version!r} is not a vMAJOR.MINOR.PATCH tag"
    if version in existing_tags:
        return [], f"{version} already exists -- releases are immutable"
    if main_fallback != version:
        return [], (
            f"origin/main still has {FALLBACK_CONST} = {main_fallback!r}; "
            f"merge the phase-1 PR before tagging"
        )
    return (
        [
            f"git tag {version} {commit}",
            f"git push origin {version}",
        ],
        "",
    )


def branch_for(version: str) -> str:
    return f"release/{version}"


def release_base(devkit: Path, run: GitRunner) -> str:
    """`GREEN` when the checkout has it, else `MAIN`."""
    ref = f"{GREEN}^{{commit}}"
    found = run(["git", "-C", str(devkit), "rev-parse", "--verify", "--quiet", ref])
    return GREEN if found.returncode == 0 else MAIN


def base_is_past(devkit: Path, tag: str, base: str, run: GitRunner) -> bool:
    """Whether `base` carries everything `tag` released: the commit the tag's bump was
    made on is in `base`'s history. Every release commit is one parent plus the bump, so
    the parent is the release's content; a `green` that has not reached it would release
    *older* work than the tag, and the diff would read that as changes owed."""
    asked = run(["git", "-C", str(devkit), "merge-base", "--is-ancestor", f"{tag}~1", base])
    return asked.returncode == 0


# One record per first-parent commit of main, newest first: sha, parents, subject.
RELEASE_LOG_FORMAT = "%H%x1f%P%x1f%s"
RELEASE_LOG_DEPTH = 400


def release_commit(log: str, version: str) -> str:
    """The commit `version`'s tag names, from `RELEASE_LOG_FORMAT` lines of main; "".

    The newest `Release <version>` commit on main's first-parent line. A merge commit is
    a release cut from `green`, and its tag goes on the second parent -- the bump on top
    of `green`, which is what the release PR's gate judged; anything else (a release
    squashed before this, or merged when main was green) is tagged as itself."""
    pattern = re.compile(rf"Release {re.escape(version)}( \(#\d+\))?")
    for line in log.splitlines():
        sha, _, rest = line.partition("\x1f")
        parents, _, subject = rest.partition("\x1f")
        if sha and pattern.fullmatch(subject.strip()):
            listed = parents.split()
            return listed[1] if len(listed) > 1 else sha
    return ""


# `unresumable`'s answer for a branch origin does not hold: the one state in which a
# `prepare` that then fails to push has lost a race rather than met a stranded branch.
NOT_ON_ORIGIN = "not on origin"


# --- the release branch's lifecycle -------------------------------------------
#
# Here rather than in `release-pipeline.py` because that module is already over every
# structural limit it has, and because what these need -- `branch_for`, `bump_fallback`,
# `NEW_PROJECT` -- is this module's vocabulary.


def unresumable(devkit: Path, version: str, run: GitRunner) -> str:
    """Why origin's `release/<version>` is not a push `prepare` made; "" when it is one.

    A run that dies between its push and its PR leaves a branch on origin with no PR,
    and `discard_stale_branch` rightly will not delete pushed work -- so every later run
    refused with "on origin but has no open PR" until somebody chose by hand. v0.11.50
    sat like that after the temp-directory cleanup raised on a file a process still
    held. The branch is resumable exactly when it is what `prepare` would push again:
    one commit, `Release <version>`, touching only `new-project.py`, whose constant
    names `version`. Anything else is somebody's work and stays a human's call.
    """
    branch = branch_for(version)
    on_origin = pushed_to_origin(devkit, branch, run)
    if not on_origin:
        return "origin could not be asked" if on_origin is None else NOT_ON_ORIGIN
    remote = f"refs/remotes/origin/{branch}"
    relative = NEW_PROJECT.relative_to(REPO_ROOT).as_posix()

    def read(*args: str) -> str | None:
        result = run(["git", "-C", str(devkit), *args])
        return result.stdout if result.returncode == 0 else None

    fetched = read("fetch", "--quiet", "origin", f"+refs/heads/{branch}:{remote}")
    if fetched is None:
        return f"{branch} could not be fetched"
    ahead = (read("rev-list", f"refs/remotes/origin/main..{remote}") or "").split()
    if len(ahead) != 1:
        return f"{branch} is {len(ahead)} commit(s) ahead of main, not one bump"
    if (read("log", "-1", "--format=%s", remote) or "").strip() != f"Release {version}":
        return f"{branch}'s commit is not `Release {version}`"
    if (read("diff", "--name-only", f"{remote}~1", remote) or "").split() != [relative]:
        return f"{branch} changes more than {relative}"
    if bump_fallback(read("show", f"{remote}:{relative}") or "", "unused")[1] != version:
        return f"{branch} does not set {FALLBACK_CONST} to {version}"
    return ""


def local_branch_exists(devkit: Path, branch: str, run: GitRunner) -> bool:
    """Whether `branch` is a local ref in `devkit`."""
    ref = f"refs/heads/{branch}"
    return run(["git", "-C", str(devkit), "rev-parse", "--verify", "--quiet", ref]).returncode == 0


def pushed_to_origin(devkit: Path, branch: str, run: GitRunner) -> bool | None:
    """Whether `branch` is on origin. `None` when origin could not be asked.

    Put to the remote rather than to a remote-tracking ref, because the checkout asking
    is one a release already failed in and may not have fetched since: the question is
    whether the work escaped, not what this clone last saw. The third answer is the one
    that matters -- the failure that strands a branch is usually the network, so the run
    that meets one is the likeliest to be offline, and it must not read "I could not
    ask" as "never pushed" and delete the branch on the strength of it.
    """
    result = run(["git", "-C", str(devkit), "ls-remote", "--heads", "origin", branch])
    if result.returncode != 0:
        return None
    return bool(result.stdout.strip())


def worktree_holding(devkit: Path, branch: str, run: GitRunner) -> str:
    """The path of the worktree checked out on `branch`, or "" when none is.

    `git worktree list --porcelain` emits a blank-line-separated record per worktree,
    `worktree <path>` first and `branch <ref>` last for a non-detached one.
    """
    listing = run(["git", "-C", str(devkit), "worktree", "list", "--porcelain"])
    if listing.returncode != 0:
        return ""
    ref = f"refs/heads/{branch}"
    path = ""
    for line in (listing.stdout or "").splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree ") :].strip()
        elif line.strip() == f"branch {ref}":
            return path
    return ""


def discard_stale_branch(devkit: Path, branch: str, run: GitRunner) -> tuple[bool, str]:
    """Clear a local `branch` an interrupted release left behind.

    Unpushed, such a branch is not a resumption point but a wall: nobody can see it,
    `git worktree add -b` refuses to reuse it, and so every later run dies in `prepare`
    until someone deletes the ref by hand -- which is how one failed push at 2am stopped
    the nightly release three nights running. There is nothing in it but a bump the next
    run recomputes from a newer `main`.

    Answers `(True, note)` when the caller may proceed -- `note` empty when there was
    nothing to clear -- and `(False, reason)` when the state needs a human.
    """
    if not local_branch_exists(devkit, branch, run):
        return True, ""
    on_origin = pushed_to_origin(devkit, branch, run)
    if on_origin is None:
        return False, (
            f"{branch} exists locally and origin could not be reached to say whether it "
            "was ever pushed -- re-run once origin answers"
        )
    if on_origin:
        return False, (
            f"{branch} is on origin but has no open PR -- reopen its PR, or delete the "
            "branch on both sides, then re-run"
        )
    # A run that was KILLED rather than returned -- OOM, a closed terminal -- leaves its
    # throwaway worktree registered, and git refuses to delete a branch a worktree holds.
    # Dropping the ref was only ever half the wall: `--yes` would then fail with
    # "cannot delete branch 'release/vX.Y.Z' used by worktree at <temp path>" on every
    # later pass, which is the same three-nights-running failure this function exists to
    # end, reached by the other door. `prune` clears registrations whose directory is
    # already gone; one that survives has to be removed, and it is this run's own
    # scratch directory holding nothing but a bump the next pass recomputes.
    run(["git", "-C", str(devkit), "worktree", "prune"])
    holder = worktree_holding(devkit, branch, run)
    if holder:
        released = run(["git", "-C", str(devkit), "worktree", "remove", holder, "--force"])
        if released.returncode != 0:
            failure = (released.stderr or released.stdout).strip()
            return False, (
                f"{branch} is held by the worktree at {holder}, which could not be "
                f"removed: {failure}"
            )
    dropped = run(["git", "-C", str(devkit), "branch", "-D", branch])
    if dropped.returncode != 0:
        failure = (dropped.stderr or dropped.stdout).strip()
        return False, f"could not delete the stale {branch}: {failure}"
    held = f" (released the worktree at {holder})" if holder else ""
    return True, f"discarded the stale unpushed {branch} left by an interrupted run{held}"


# Where a refused commit's or push's findings survive the worktree that wrote them. A
# git hook writes its failure artifacts under the *committing tree's* `logs/` -- the
# throwaway worktree `prepare` deletes in its `finally` -- and says only "details in
# logs\test-failures.log". So the push gate's refusals were reported with the failing
# test named nowhere, and three were triaged blind (84ada64c, a8464675, 3355a63a). The
# push no longer runs that gate (SKIP_PUSH_GATE), but the commit stage and the branch
# policy still run hooks here, and the next one to refuse should not be blind either.
# Overwritten per failed prepare, like every other failure artifact.
SALVAGE_DIR = Path("logs") / "release-prepare"

# Per salvaged artifact, in the detail the pipeline prints. The copy under SALVAGE_DIR
# is whole; this is what reaches the scheduled job's `.failed.log`, which is the file
# the ledger row names and the one a fixer is sent to read.
SALVAGE_EXCERPT_LINES = 60


def salvage_artifacts(tree: Path, devkit: Path) -> str:
    """Copy `tree`'s non-empty `logs/*.log` into `devkit`'s SALVAGE_DIR; say what they hold.

    Answers "" when the tree wrote none. Otherwise, each file's new path followed by
    its first SALVAGE_EXCERPT_LINES lines, so the reason reaches the report without a
    second file to find. Best effort: a copy that fails is named, never raised --
    this runs on the way out of an error it must not replace.
    """
    target = devkit / SALVAGE_DIR
    shutil.rmtree(target, ignore_errors=True)
    found = sorted(p for p in (tree / "logs").glob("*.log") if p.is_file() and p.stat().st_size)
    if not found:
        return ""
    parts: list[str] = []
    for source in found:
        kept = (SALVAGE_DIR / source.name).as_posix()
        try:
            text = source.read_text(encoding="utf-8", errors="replace")
            target.mkdir(parents=True, exist_ok=True)
            (target / source.name).write_text(text, encoding="utf-8")
        except OSError as exc:
            parts.append(f"could not keep {source.name} from the deleted worktree: {exc}")
            continue
        lines = text.splitlines()
        excerpt = "\n".join(lines[:SALVAGE_EXCERPT_LINES])
        cut = len(lines) - SALVAGE_EXCERPT_LINES
        more = f"\n... {cut} more line(s) in {kept}" if cut > 0 else ""
        parts.append(f"kept from the deleted worktree as {kept}:\n{excerpt}{more}")
    return "\n".join(parts)


def push_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """`base` (the process environment by default) with SKIP_PUSH_GATE added to `SKIP`.

    Added, not assigned: `SKIP` is pre-commit's comma-separated list, and one the
    caller already set names hooks it meant to skip too.
    """
    env = dict(os.environ if base is None else base)
    skipped = [s for s in env.get("SKIP", "").split(",") if s.strip()]
    if SKIP_PUSH_GATE not in skipped:
        skipped.append(SKIP_PUSH_GATE)
    env["SKIP"] = ",".join(skipped)
    return env


def unprovisioned_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """`base` (the process environment by default) telling `post-checkout` not to provision.

    The variable is `worktree_env.SKIP_PROVISION_VAR`, spelled here because this module
    imports nothing of devkit's; a test holds the two spellings together.
    """
    env = dict(os.environ if base is None else base)
    env[SKIP_PROVISION_VAR] = "1"
    return env


def said_or_exit(result: subprocess.CompletedProcess[str]) -> str:
    """What a failed command said, or its exit code when it said nothing.

    A git killed mid-run -- a logoff ends it with 0x40010004 -- writes no output, and
    the 2026-12-04 release then logged `prepare failed: ` with nothing after it, a
    ledger row no fixer could read a cause from.
    """
    said = "\n".join(s.strip() for s in (result.stderr, result.stdout) if s and s.strip())
    return said or f"exit {result.returncode} ({result.returncode:#x}) with no output"


def prepare(
    devkit: Path, version: str, run: GitRunner, say: Callable[[str], None], base: str = MAIN
) -> tuple[bool, str]:
    """Bump, commit and push `release/<version>`, in a worktree cut from `base`
    (`release_base`: `green` when there is one)."""
    branch = branch_for(version)
    cleared, note = discard_stale_branch(devkit, branch, run)
    if not cleared:
        return False, note
    if note:
        say(note)
    pushed = False
    # A file left in the throwaway tree must not undo a push that already happened: the
    # 2026-10-06 run pushed release/v0.11.50, then died here on a `.pyd` some process
    # still held, before its PR -- so the cleanup is best effort, and what it leaves is
    # %TEMP%'s to reap. The tree is cut unprovisioned for the same reason: the global
    # `post-checkout` hook would `uv sync` a `.venv` into it, minutes of work and a tree
    # of DLLs for a one-line bump whose commit hooks borrow the checkout's venv anyway.
    with tempfile.TemporaryDirectory(prefix="devkit-release-", ignore_cleanup_errors=True) as tmp:
        path = Path(tmp) / branch.replace("/", "-")
        add = run(
            ["git", "-C", str(devkit), "worktree", "add", "-b", branch, str(path), base],
            env=unprovisioned_env(),
        )
        if add.returncode != 0:
            return False, f"`git worktree add -b {branch}`: {said_or_exit(add)}"
        try:
            target = path / NEW_PROJECT.relative_to(REPO_ROOT)
            updated, previous = bump_fallback(target.read_text(encoding="utf-8"), version)
            if previous is None:
                return False, f"no {FALLBACK_CONST} in {target.name}"
            target.write_text(updated, encoding="utf-8", newline="\n")
            for step in (
                ("commit", "-am", f"Release {version}"),
                ("push", "-u", "origin", branch),
            ):
                command = ["git", "-C", str(path), *step]
                result = run(command, env=push_env()) if step[0] == "push" else run(command)
                if result.returncode != 0:
                    # Both streams: a pre-push hook's findings arrive on stdout, and
                    # git's stderr alone is "failed to push some refs".
                    said = "\n".join(s.strip() for s in (result.stdout, result.stderr) if s)
                    kept = salvage_artifacts(path, devkit)
                    return False, f"`git {' '.join(step)}`: {said.strip()}" + (
                        f"\n{kept}" if kept else ""
                    )
            pushed = True
        finally:
            run(["git", "-C", str(devkit), "worktree", "remove", "--force", str(path)])
            # The branch outlives the worktree only once the push has put it on the
            # remote, where the local ref is what `gh pr create --head` resolves. Left
            # behind after a failed push it strands every later run instead, so every
            # exit but that one takes it along -- the bump is one line, recomputed here.
            if not pushed:
                run(["git", "-C", str(devkit), "branch", "-D", branch])
    return True, branch


def bring_up_to(devkit: Path, branch: str, base: str, run: GitRunner) -> tuple[bool, str]:
    """Merge `base` into origin's `branch` and push it: `(ok, what happened)`.

    A release PR cut from `green` is reused while it stays open, and its gate judges the
    `green` it was cut from. #857 was cut on 2026-11-26 from a green whose pre-commit gate
    was red; the fix merged and `green` moved past it, but every later run reused #857,
    re-read its three-day-old red, and stopped the release -- so v0.11.102 stayed the
    newest tag, and consumers pinning it failed on `[delivery] e2e` it could not deliver.
    `gh pr update-branch` would bring in `main`, whose red `green` exists to keep out, so
    this merges `base` itself. A fast-forward push, never a force: the bump stays.
    `(True, "")` when the branch already carries `base`.
    """
    remote = f"refs/remotes/origin/{branch}"
    fetched = run(["git", "-C", str(devkit), "fetch", "--quiet", "origin"])
    if fetched.returncode != 0:
        return False, f"could not fetch origin: {(fetched.stderr or fetched.stdout).strip()}"
    current = run(["git", "-C", str(devkit), "merge-base", "--is-ancestor", base, remote])
    if current.returncode == 0:
        return True, ""
    with tempfile.TemporaryDirectory(prefix="devkit-release-", ignore_cleanup_errors=True) as tmp:
        path = Path(tmp) / branch.replace("/", "-")
        add = run(
            ["git", "-C", str(devkit), "worktree", "add", "-B", branch, str(path), remote],
            env=unprovisioned_env(),
        )
        if add.returncode != 0:
            return False, f"`git worktree add -B {branch}`: {said_or_exit(add)}"
        try:
            for step in (
                ("merge", "--no-edit", "-m", f"Bring {branch} up to {base}", base),
                ("push", "origin", f"HEAD:refs/heads/{branch}"),
            ):
                command = ["git", "-C", str(path), *step]
                result = run(command, env=push_env()) if step[0] == "push" else run(command)
                if result.returncode != 0:
                    said = "\n".join(s.strip() for s in (result.stdout, result.stderr) if s)
                    return False, f"`git {step[0]}` of {base} into {branch}: {said.strip()}"
        finally:
            run(["git", "-C", str(devkit), "worktree", "remove", "--force", str(path)])
    return True, f"brought {branch} up to {base}"


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(REPO_ROOT), *args],
        capture_output=True,
        text=True,
        check=False,
        creationflags=NO_WINDOW,
    )


def existing_tags() -> set[str]:
    """Every local tag; raises `RuntimeError` with git's words when git cannot say.

    An empty set here would pass both plans' "that tag already exists" refusal, so an
    unreadable checkout must not be read as one with no tags.
    """
    result = _git("tag", "--list")
    if result.returncode != 0:
        raise RuntimeError(
            (result.stderr or result.stdout).strip() or f"git exit {result.returncode}"
        )
    return {line.strip() for line in result.stdout.splitlines() if line.strip()}


def main_fallback() -> str:
    """`FALLBACK_DEVKIT_REF` as it stands on `origin/main`, or "" if unreadable."""
    _git("fetch", "--quiet", "origin")
    result = _git("show", f"origin/main:{NEW_PROJECT.relative_to(REPO_ROOT).as_posix()}")
    if result.returncode != 0:
        return ""
    return bump_fallback(result.stdout, "unused")[1] or ""


def _run(steps: tuple[tuple[str, ...], ...]) -> int:
    """Run git steps in order, stopping at the first failure."""
    for step in steps:
        result = _git(*step)
        if result.returncode != 0:
            print(f"release: FAILED at `git {' '.join(step)}`", file=sys.stderr)
            print((result.stderr or result.stdout).rstrip(), file=sys.stderr)
            return 2
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("version", help="the tag to cut, e.g. v0.5.3")
    parser.add_argument(
        "--tag",
        action="store_true",
        help="phase 2: tag the release commit, once the phase-1 PR has merged",
    )
    parser.add_argument(
        "--commit",
        default=MAIN,
        help="phase 2: the commit to tag -- the release branch's bump; origin/main by default",
    )
    apply_mode = parser.add_mutually_exclusive_group()
    apply_mode.add_argument("--dry-run", dest="dry_run", action="store_true", default=True)
    apply_mode.add_argument("--yes", dest="dry_run", action="store_false")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)

    # Phase 2's `main_fallback` fetches first, so the tags are read after it: a tag
    # pushed since the last fetch has to be seen by the "already exists" refusal.
    landed = main_fallback() if args.tag else ""
    try:
        tags = existing_tags()
    except RuntimeError as exc:
        print(f"release: could not read devkit's tags: {exc}", file=sys.stderr)
        return 2

    if args.tag:
        steps, refusal = tag_plan(args.version, landed, tags, args.commit)
    else:
        source = NEW_PROJECT.read_text(encoding="utf-8")
        updated, previous = bump_fallback(source, args.version)
        if previous is None:
            print(f"release: no {FALLBACK_CONST} in {NEW_PROJECT.name}", file=sys.stderr)
            return 2
        steps, refusal = prepare_plan(args.version, previous, tags)

    if refusal:
        print(f"release: {refusal}", file=sys.stderr)
        return 2

    print(f"release: {args.version} ({'tag' if args.tag else 'prepare'})")
    for index, step in enumerate(steps, 1):
        print(f"  {index}. {step}")
    if args.dry_run:
        print("\nDry run -- nothing was changed. Re-run with --yes to apply.")
        return 0

    if args.tag:
        # Tagging a remote ref or a sha by name, not HEAD: the merge happened on the
        # remote, and a stale local checkout would otherwise tag the wrong commit.
        code = _run((("tag", args.version, args.commit), ("push", "origin", args.version)))
        if code == 0:
            print(f"release: {args.version} tagged at {args.commit}. Consumers can adopt it now.")
        return code

    branch = branch_for(args.version)
    NEW_PROJECT.write_text(updated, encoding="utf-8", newline="\n")
    code = _run(
        (
            ("checkout", "-b", branch),
            ("commit", "-am", f"Release {args.version}"),
            ("push", "-u", "origin", branch),
        )
    )
    if code != 0:
        return code
    print(
        f"release: pushed {branch}. Open its PR against main and merge it, then:\n"
        f"  python scripts/release.py {args.version} --tag --yes"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
