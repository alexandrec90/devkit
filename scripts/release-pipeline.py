#!/usr/bin/env python3
"""One click from a merged vendored fix to every consumer's adoption PR.

`release.py` automates the two *halves* of a release and `RELEASING.md` narrates the
seam between them: open the prepare PR, wait for its gate, read the gate correctly,
merge, dispatch the tag workflow, wait again, fetch, then upgrade every consumer. Each
of those is one command, and every one of them was a human's -- which in this workspace
means a coding agent's, since that is who runs commands here. A release therefore cost
a session, and the cost fell exactly when nobody wanted to spend one: right after
merging the fix that made the release necessary.

So the seam is the thing this automates, and `Devkit: Cut Release` is the click that
runs it. It is **also** a scheduled job -- see `install-release-schedule.py` -- because
the decision it encodes turned out to be smaller than it looked.

"Tag every merge to main" really is the wrong automation, and not for the ordering
reason `release.yml`'s header gives: that objection is to tagging the merge commit
*itself*, which this script never does. The real objection is cost. A doc fix, a
generator change or a test is not a thing any consumer can adopt, and tagging one
spends a release plus an adoption PR in every project to deliver nothing.

But **"release what a consumer cannot otherwise reach" is not a judgement at all.**
`release_needed` computes it from the diff between the newest tag and `origin/green`,
restricted to the two tiers a consumer actually receives -- the vendored `MANIFEST`
and the published pre-commit channel. That is the same condition `upgrade-project.py`
already detects and warns about, so the nightly pass was in the position of announcing
a problem it had everything it needed to fix. `--if-needed` is that predicate as a
flag, and it is the entire difference between the click and the 2am pass.

What it does, in order:

1.  pick the version (`patch`/`minor`/`major` off the newest tag, or an explicit `vX.Y.Z`)
2.  bump `FALLBACK_DEVKIT_REF` on a `release/vX.Y.Z` branch cut from `origin/green`
    (`release_base`: the newest commit whose gate passed, so a red main tip holds no
    release; `origin/main` only where there is no `green`)
3.  open its PR **as the authenticated user**, never as a token -- a bot-authored PR
    gets no PR Gate, which is the trap `RELEASING.md` warns about
4.  wait for the gate in one blocking call -- on a `release/` PR it judges the branch's
    own head, not GitHub's merge with main (`pr-gate.yml`)
5.  **verify the red is the expected red** -- see `gate_verdict`
6.  merge it as a merge commit (`merge_argv`), so the bump commit is in main's history
7.  dispatch `release.yml phase=tag` at that bump commit (`release_tag_commit`), which
    runs the suite against it before pushing the tag, and wait for it
8.  fetch the new tag, re-run the gate on the default branch (the merge's own run
    predates the tag, so it is red by construction), and hand off to
    `upgrade-project.py`, which opens an adoption PR
    per consumer and labels each one for auto-merge

Step 8's *scope* is the one thing a hand run can say that the schedule cannot:
`--projects` takes the consumers to adopt in, comma-delimited, and omitting it means
`--all`, which is what the 2am pass wants. Narrowing it does not narrow the release --
the tag is the tag -- it decides only whose adoption PR opens tonight.

Step 5 is the one that earns the script. Every other step is a command someone could
type; that one is a judgement -- *this* failing check, and only this one, is the
release's own chicken-and-egg -- and a judgement typed at 1am against a red PR is how a
genuinely broken release gets merged. Encoded, it is also the only step that can refuse.

**Nothing here touches the static checkout's working tree.** The bump happens in a
throwaway worktree cut from `origin/green`, so a release can be cut while the checkout
sits on someone else's branch with uncommitted work -- unlike `release.py --yes`, which
runs `git checkout -b` in place. It writes no artifact of its own, because both of its
callers wrap it in `log-wrap.py`: `devkit_project.plan_command` does it for the click,
and `install-release-schedule.py` does it for the scheduled pass, under a *different*
label so a click cannot overwrite the unattended run's only record.

Pure and stdlib-only; every decision is an importable function tested in
`tests/test_release_pipeline.py`.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import functools
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "hooks"))  # the vendored tier
import gate_evidence
import harness_events
import job_claims
import precommit_store
import release
import sweep
import task_branch
import utf8_console

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = Path(__file__).resolve().parent

# Spelled once, from `sweep`, so this module holds no second definition of the flag the
# scheduled-job suite scans for. See `_run`.
NO_WINDOW = sweep.NO_WINDOW

# The check whose failure a release is *supposed* to cause, and the job that reports it.
#
# `test_fallback_devkit_ref_tracks_the_newest_tag` compares `FALLBACK_DEVKIT_REF`
# against `git describe --tags`. On a prepare PR the constant already names the release
# and the tag does not exist yet, so it fails by construction -- and it has to stay that
# way round: the alternative orderings either tag a commit whose constant is stale, or
# delete the one check that catches a fallback nobody bumped. `RELEASING.md` calls this
# "expect exactly one red test"; this is that sentence as code.
EXPECTED_RED_TEST = "test_fallback_devkit_ref_tracks_the_newest_tag"
GATE_TEST_JOB = "Lint + hook-script tests"
GATE_TEST_ARTIFACT = "test-failures"
GATE_TEST_ARTIFACT_FILE = "logs/test-failures.log"

RELEASE_WORKFLOW = "release.yml"

# The second tier a release delivers, and the one `MANIFEST` does not cover.
#
# devkit ships through two channels (see `scripts/CLAUDE.md`, "The two channels"). The vendored
# tier is copied in by `sync-devkit.py --pull` and is exactly `MANIFEST`. The pre-commit
# tier is *not*: a consumer pins devkit by `rev` in its `.pre-commit-config.yaml` and
# pre-commit clones this repo at that rev, so these files reach a consumer only when a
# tag exists to pin. That is the failure `RELEASING.md` records -- a rendered config
# requesting hook ids its pinned tag could not serve, which aborted a new project's
# first commit -- and a trigger reading `MANIFEST` alone would miss every instance of
# it, because neither of these paths is vendored.
PUBLISHED_CHANNEL = (".pre-commit-hooks.yaml", "scripts/precommit/")

# Bump levels, and how each moves (major, minor, patch).
BUMPS: dict[str, tuple[int, int, int]] = {
    "major": (1, 0, 0),
    "minor": (0, 1, 0),
    "patch": (0, 0, 1),
}

# The first release of a repo that has none. Only reachable in a fresh clone of a
# fork -- devkit itself has tags -- but "no tags" must resolve to a version rather
# than to a crash, since the whole point of this script is to be the thing that ends
# the untagged state.
FIRST_VERSION = "v0.1.0"

# How long to wait for a dispatched workflow to appear in `gh run list`. The dispatch
# returns before the run is queryable, so the id has to be discovered by polling; this
# is a subprocess loop in a terminal, not an agent poll, and costs nothing but seconds.
RUN_DISCOVERY_TIMEOUT = 120.0
RUN_DISCOVERY_INTERVAL = 5.0

# `gh pr checks --watch` fails immediately when a PR has no checks yet, which is the
# normal state for the first few seconds after `gh pr create`. Retried rather than
# treated as "the gate is done".
CHECKS_APPEAR_TIMEOUT = 180.0
CHECKS_APPEAR_INTERVAL = 10.0

# How long a gate still running, or a `gh` call GitHub refuses for its rate limit, is
# waited on. On 2026-12-18 the GraphQL limit refused every call for minutes, on two PCs
# in turn: `--watch` exited at once, the 180 s above went in sixteen refusals and #1114
# was judged on a gate still running (4965658f), and the merge was refused once and
# never asked again (ae45afc9). Short of the hour the budget resets on, so the wait and
# the gate together stay inside `job_claims.RELEASE`'s TTL of 1h30: a 90-minute wait
# could outlast that claim and let a second PC cut the same release.
GH_REFUSED_TIMEOUT = 1800.0
GH_REFUSED_INTERVAL = 60.0
# How often `--watch` asks: every ask is a GraphQL query, and gh's default is 10 s.
WATCH_INTERVAL_SECONDS = 30

VERDICT_PROCEED = "PROCEED"
VERDICT_WAIT = "WAIT"
VERDICT_STOP = "STOP"


# --- pure decisions ---------------------------------------------------------


def parse_version(tag: str) -> tuple[int, int, int] | None:
    """`(major, minor, patch)` for a release tag, or None when it is not one."""
    if not release.valid_version(tag):
        return None
    major, minor, patch = tag.lstrip("v").split(".")
    return int(major), int(minor), int(patch)


def newest_release(tags: Sequence[str]) -> str:
    """The highest release tag in `tags`, or "" when there are none.

    Ordered numerically, never lexically: `v0.9.0` sorts *after* `v0.11.1` as a string,
    and a release pipeline that believes that cuts `v0.9.1` over the top of eleven
    releases. `git tag --sort=-v:refname` gets this right and this function exists so
    the answer does not depend on the caller having remembered to ask for it.
    """
    parsed = [(parse_version(tag), tag) for tag in tags]
    ranked = [(version, tag) for version, tag in parsed if version is not None]
    if not ranked:
        return ""
    return max(ranked)[1]


def next_version(tags: Sequence[str], level: str) -> tuple[str, str]:
    """`(version, refusal)` for `level` against the tags that already exist.

    `level` is a bump name or an explicit `vX.Y.Z`. An explicit version is still
    checked against `tags`: releases are immutable, and re-cutting one silently would
    move a ref that consumers pin.
    """
    if level in BUMPS:
        newest = newest_release(tags)
        if not newest:
            return FIRST_VERSION, ""
        # `newest_release` only ever returns a tag it could parse, so `parse_version`
        # cannot be None here -- written as a fallback rather than an assertion because
        # `S101` is on, and because a release pipeline is a poor place to discover that
        # `-O` strips your checks.
        major, minor, patch = parse_version(newest) or (0, 0, 0)
        if level == "major":
            bumped = (major + 1, 0, 0)
        elif level == "minor":
            bumped = (major, minor + 1, 0)
        else:
            bumped = (major, minor, patch + 1)
        return f"v{bumped[0]}.{bumped[1]}.{bumped[2]}", ""
    if not release.valid_version(level):
        return "", (
            f"{level!r} is neither a bump level ({', '.join(sorted(BUMPS))}) "
            f"nor a vMAJOR.MINOR.PATCH tag"
        )
    if level in tags:
        return "", f"{level} already exists -- releases are immutable, pick the next patch"
    return level, ""


def failing_test_names(artifact_text: str) -> list[str]:
    """Every test named as failing in a `logs/test-failures.log`, sorted and deduped.

    Read from both spellings pytest offers, because the artifact may hold either: the
    `___ test_name ___` banner that opens each failure block, and the `FAILED
    path::test_name - reason` line in the short summary. `run-tests.py` keeps both
    sections, but it also *caps* each block, so a run with many failures can lose a
    banner to truncation while its summary line survives -- and reading one source
    only would then under-report, which for `gate_verdict` means merging a release on
    the strength of a failure list that was quietly incomplete.
    """
    names: set[str] = set()
    for line in artifact_text.splitlines():
        stripped = line.strip()
        banner = re.fullmatch(r"_{2,}\s+(.+?)\s+_{2,}", stripped)
        if banner:
            names.add(banner.group(1).strip())
            continue
        if stripped.startswith("FAILED "):
            target = stripped[len("FAILED ") :].split(" - ", 1)[0].strip()
            names.add(target.rsplit("::", 1)[-1].strip())
    return sorted(name for name in names if name)


@dataclass(frozen=True)
class Gate:
    """What GitHub says about a PR's checks, reduced to the three answers that matter."""

    state: str  # PENDING / PASSED / FAILED / NONE
    failed: tuple[str, ...] = ()
    pending: tuple[str, ...] = ()


def gate_state(rollup: Sequence[dict]) -> Gate:
    """Reduce a `statusCheckRollup` to a `Gate`.

    NONE rather than PASSED for an empty rollup. "No checks reported" and "every check
    passed" are different answers and only one of them may be merged on -- the same
    distinction `worktree.rollup_conclusion` draws, kept here because this caller needs
    the failing checks *by name* and that reduction throws them away.
    """
    failed: list[str] = []
    pending: list[str] = []
    for check in rollup:
        name = str(check.get("name") or check.get("context") or "?")
        status = str(check.get("status") or "").upper()
        # A CheckRun reports `conclusion`; a legacy commit status reports `state`.
        conclusion = str(check.get("conclusion") or check.get("state") or "").upper()
        # One with a conclusion is finished: GitHub can leave `status` behind (homelab #95).
        if status and status != "COMPLETED" and not conclusion:
            pending.append(name)
        elif conclusion in ("SUCCESS", "NEUTRAL", "SKIPPED"):
            continue
        elif conclusion:
            failed.append(name)
        else:
            pending.append(name)
    if pending:
        return Gate("PENDING", tuple(failed), tuple(pending))
    if failed:
        return Gate("FAILED", tuple(failed), ())
    if not rollup:
        return Gate("NONE")
    return Gate("PASSED")


def gate_verdict(gate: Gate, failing_tests: Sequence[str]) -> tuple[str, str]:
    """`(verdict, reason)`: may this release PR be merged?

    The whole judgement, in one place, because it is the step a tired human gets wrong.
    A prepare PR is red **on purpose** and the temptation is to read any red as that
    red. It is only the expected one when three things hold at once: the sole failing
    check is the test job, the artifact could actually be read, and the sole failing
    test in it is `EXPECTED_RED_TEST`. A second failing test in the same job, or a
    failing `pre-commit`, is a release that would ship broken.

    A fully green gate proceeds too. That is not the documented case -- it means CI
    could not resolve a tag to compare against, so the check skipped -- but green is
    not a reason to refuse, and refusing it would strand the release with nothing a
    human could do about it.
    """
    if gate.state == "PENDING":
        return VERDICT_WAIT, f"still running: {', '.join(gate.pending)}"
    if gate.state == "NONE":
        return VERDICT_STOP, (
            "the PR reports no checks at all. A PR opened by a token gets no gate -- "
            "check that `gh auth status` names a user, not an app."
        )
    if gate.state == "PASSED":
        return VERDICT_PROCEED, (
            f"every check passed ({EXPECTED_RED_TEST} skipped -- CI could resolve no tag)"
        )
    others = [name for name in gate.failed if name != GATE_TEST_JOB]
    if others:
        return VERDICT_STOP, (
            f"{', '.join(others)} failed, which no release is expected to cause. "
            f"Fix it on main and re-run this task."
        )
    if not failing_tests:
        return VERDICT_STOP, (
            f"{GATE_TEST_JOB} failed but its {GATE_TEST_ARTIFACT} artifact named no "
            f"tests, so the failure cannot be identified as the expected one. It may "
            f"be a lint or hook-test failure, which runs before the suite."
        )
    unexpected = [name for name in failing_tests if name != EXPECTED_RED_TEST]
    if unexpected:
        return VERDICT_STOP, (
            f"{len(unexpected)} test(s) beyond the expected {EXPECTED_RED_TEST} "
            f"failed: {', '.join(unexpected)}"
        )
    return VERDICT_PROCEED, (
        f"{EXPECTED_RED_TEST} is the only failure, which is what a prepare PR is "
        f"supposed to cause -- the tag it looks for does not exist yet"
    )


def pr_number_from_url(url: str) -> int:
    """The PR number `gh pr create` printed, or 0 when its output was not a PR URL."""
    match = re.search(r"/pull/(\d+)", url.strip())
    return int(match.group(1)) if match else 0


def in_published_channel(path: str) -> bool:
    """True for a repo-relative path a consumer receives through the pre-commit `rev`.

    A prefix match on a directory and an exact match on a file, deliberately: everything
    under `scripts/precommit/` is executed straight out of pre-commit's clone, while at
    the top level only `.pre-commit-hooks.yaml` is published -- `.pre-commit-config.yaml`
    beside it is devkit's own wiring and reaches nobody.
    """
    cleaned = path.strip().replace("\\", "/")
    if not cleaned:
        return False
    return any(
        cleaned == entry or (entry.endswith("/") and cleaned.startswith(entry))
        for entry in PUBLISHED_CHANNEL
    )


def deliverable_changes(paths: Sequence[str], vendored: Sequence[str]) -> list[str]:
    """The subset of `paths` that a release is the only way to deliver.

    Pure, and split out from the git call for that reason: this is the whole trigger
    predicate, and "would tonight cut a release?" has to be answerable from a list of
    filenames in a test rather than from a repository in a particular state.
    """
    manifest = {entry.replace("\\", "/") for entry in vendored}
    hit = {
        cleaned
        for path in paths
        if (cleaned := path.strip().replace("\\", "/"))
        and (cleaned in manifest or in_published_channel(cleaned))
    }
    return sorted(hit)


def adoption_scope(projects: Sequence[str]) -> str:
    """The one argv token that tells `upgrade-project.py` which consumers to adopt in.

    `--all` when `--projects` named nothing, which is what the scheduled pass wants -- a
    release nobody is watching should reach every consumer, and only a human running it
    by hand has a reason to narrow it.

    One token rather than a flag and a value, because a selection is a positional
    for that script; and spelled once here because it appears three times -- the command,
    the dry run's plan, and the retry line printed when the adoption pass fails. A retry
    naming a different scope from the run it retries is a remedy for something else.
    """
    return ",".join(projects) if projects else "--all"


def plan_steps(version: str, adopt: bool, projects: Sequence[str] = ()) -> list[str]:
    """The dry run's account of itself: what `--yes` would do, in order."""
    steps = [
        f"cut {release.branch_for(version)} from origin/green (origin/main if there is no "
        "green) in a throwaway worktree",
        f"set {release.FALLBACK_CONST} = {version!r} in scripts/new-project.py, and commit it",
        f"push {release.branch_for(version)} (SKIP={release.SKIP_PUSH_GATE}: CI is its "
        "gate) and open its PR against main",
        f"wait for PR Gate, then verify {EXPECTED_RED_TEST} is its only failure",
        "merge the PR as a merge commit",
        f"dispatch {RELEASE_WORKFLOW} phase=tag at the bump commit, which tests it then "
        f"pushes {version}",
        "fetch the new tag",
    ]
    if adopt:
        who = ", ".join(projects) if projects else "every consumer"
        steps.append(
            f"run upgrade-project.py {adoption_scope(projects)} --yes "
            f"to open an adoption PR in {who}"
        )
    return steps


# --- process plumbing -------------------------------------------------------


def inherited_streams() -> dict[str, object]:
    """`stdout`/`stderr` to hand a non-capturing child, or `{}` when there is nothing.

    The other half of `NO_WINDOW`, and the half that is easy to ship without noticing:
    the flag gives the child a console of its own, so a child that captures nothing
    writes to *that* console rather than to the handles it inherited. Naming them puts
    the output back where the caller can see it -- which under the scheduled pass is
    `log-wrap.py`'s pipe, i.e. the artifact.

    Empty when a stream has no file descriptor to pass down: `None` under a bare
    `pythonw.exe`, and a capture object under pytest. Both would raise if handed to
    `subprocess`. Same shape and same reasoning as `docker-maint.inherited_streams`,
    duplicated rather than imported for the reason `install-docker-prune.windowless`
    gives: six lines are not worth coupling two scripts' lifecycles.
    """
    streams: dict[str, Any] = {}
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        try:
            stream.fileno()  # type: ignore[union-attr]
        except (AttributeError, OSError, ValueError):
            continue
        streams[name] = stream
    return streams


def _run(
    cmd: Sequence[str],
    cwd: Path | None = None,
    capture: bool = True,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run `cmd`, capturing by default.

    The single spawn site in this module, which is what lets the console discipline be
    one keyword rather than a rule every future call has to remember. It is needed
    because this script is no longer only a click: under `devkit-release` the parent is
    `pythonw.exe`, and a console child spawned from a console-less parent gets a fresh
    **visible** window -- at 2am, once per `gh` call, which is dozens.

    `NO_WINDOW` alone would trade that flicker for a silent artifact, so the two travel
    together: the flag, and `inherited_streams()` for the steps that stream (`gh run
    watch` and the upgrade hand-off). Capturing calls need neither, and pass neither.

    The PATH goes through `sweep.closed_path`: with a quote left open in it, `gh` finds no
    git, and every answer about a PR reads as "there is none" (aaf27352).
    """
    streams: dict[str, Any] = {} if capture else inherited_streams()
    return subprocess.run(
        list(cmd),
        cwd=str(cwd) if cwd else None,
        capture_output=capture,
        text=True,
        check=False,
        creationflags=NO_WINDOW,
        env=sweep.closed_path(env),
        **streams,
    )


def _gh_json(args: Sequence[str], cwd: Path) -> object | None:
    result = _run(["gh", *args], cwd=cwd)
    if result.returncode != 0:
        return None
    try:
        return json.loads(result.stdout or "null")
    except json.JSONDecodeError:
        return None


def existing_tags(devkit: Path) -> list[str]:
    """Every tag in `devkit`; raises `RuntimeError` with git's words when git cannot say.

    Never [] for a failure: that is `next_version`'s cue for a *first* release, and on
    2026-09-25 a checkout refused for dubious ownership planned v0.1.0 over v0.9.1.
    """
    result = _run(["git", "-C", str(devkit), "tag", "--list"])
    if result.returncode != 0:
        raise RuntimeError(
            (result.stderr or result.stdout).strip() or f"git exit {result.returncode}"
        )
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def tag_missing(devkit: Path, version: str) -> str:
    """Why `version` is not in `devkit` after a fetch, or "" when it is there."""
    _run(["git", "-C", str(devkit), "fetch", "--tags", "--quiet", "origin"])
    try:
        if version in existing_tags(devkit):
            return ""
    except RuntimeError as exc:
        return f"{version} was pushed by {RELEASE_WORKFLOW} but its tags are unreadable here: {exc}"
    return f"{RELEASE_WORKFLOW} reported success but {version} is not here after a fetch"


def regate_default_branch(devkit: Path, branch: str = "") -> str:
    """Re-run the gate on the default branch now the tag exists; what to say about it.

    The merge's own gate ran before the tag was pushed, and `EXPECTED_RED_TEST` excuses
    that only by recognising the commit's subject. A run with the tag in place compares
    the constant for real, and that is the verdict worth leaving on the branch. Not waited
    on, and a dispatch that fails is said, not fatal: the release is cut either way.
    """
    branch = branch or task_branch.detect_default_branch(sweep.git_for(devkit), fallback="main")
    done = _run(["gh", "workflow", "run", gate_evidence.GATE_WORKFLOW, "--ref", branch], cwd=devkit)
    if done.returncode != 0:
        why = " ".join((done.stderr or done.stdout or "").split())
        return f"could not re-run {gate_evidence.GATE_WORKFLOW} on {branch}: {why}"
    return f"re-ran {gate_evidence.GATE_WORKFLOW} on {branch}, so its last verdict is on the tag"


@functools.cache
def upgrade_module():
    """`scripts/upgrade-project.py`, loaded by path, once: `main` asks first as it starts,
    and the gate waits after that are long enough for the checkout to move, when a second
    load would put a new file over the old modules in memory (7e6d7173).

    Hyphenated filename, hence the loader. Two questions are answered from there rather
    than reimplemented here -- what the `MANIFEST` vendors, and how a comma-delimited
    selection is split -- and both for the same reason: the adoption pass *is* that
    script, so a second spelling in this file would agree with it until the day one of
    them was the reason a release did not fire, or adopted somewhere nobody ticked.
    """
    loader_dir = SCRIPTS_DIR / "precommit"
    if str(loader_dir) not in sys.path:
        sys.path.insert(0, str(loader_dir))
    # Resolved by the insert above; `scripts/precommit/` is not an importable package.
    from _loader import load_by_path

    return load_by_path("_upgrade_project", SCRIPTS_DIR / "upgrade-project.py")


def vendored_paths() -> list[str]:
    """Every path in the vendored `MANIFEST`, or [] when it cannot be read.

    Goes through `upgrade-project.manifest_paths` rather than reading `sync-devkit.py`
    again here. That function already resolves the manifest from its owner, and a second
    spelling of "what is vendored" is the kind of copy that nothing compares -- the two
    would agree until one of them was the reason a release did not fire.
    """
    return list(upgrade_module().manifest_paths())


def release_base(devkit: Path) -> str:
    """What a release is cut from: `origin/green`, or `origin/main` with no `green`."""
    return release.release_base(devkit, _run)


def changed_since_tag(devkit: Path, tag: str, ref: str = "") -> list[str]:
    """Repo-relative paths `ref` (`origin/<default>` by default) carries that `tag` does
    not; [] on error."""
    git = sweep.git_for(devkit)
    default_branch = task_branch.detect_default_branch(git, fallback="main")
    if not default_branch:
        return []
    result = git("diff", "--name-only", f"{tag}..{ref or f'origin/{default_branch}'}")
    if result.returncode != 0:
        return []
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def release_needed(devkit: Path, tag: str, base: str = "") -> list[str]:
    """What `tag` cannot deliver that `base` has: the `--if-needed` predicate.

    `base` is what the release would be cut from (`release_base`): `green`, the newest
    commit whose gate passed, whatever main's tip is doing -- a red main holds no
    release. A `green` that has not reached what `tag` released owes nothing: its diff
    against the tag would read older work as changes (`release.base_is_past`).

    Empty means every change on `base` since the last release is devkit's own -- a doc,
    a generator change, a test, this file -- and cutting a tag for it would spend an
    adoption PR in every consumer to deliver nothing they can run.

    Non-empty is the state that made `sync-devkit.py --check` red in all five consumers
    at once, and it is not a judgement call: those files exist on main, no tag carries
    them, and a consumer has no way to reach them until one does.

    Best-effort in the same way `upgrade-project.unreleased_vendored_changes` is -- an
    unreadable checkout answers "nothing owed" rather than failing. The bias is
    deliberate: a false negative costs a night's delay and the nightly `upgrade` pass
    still says a release is owed, while a false positive would cut a release from a
    repository state this could not read.
    """
    try:
        base = base or release_base(devkit)
        if base == release.GREEN and not release.base_is_past(devkit, tag, base, _run):
            return []
        return deliverable_changes(changed_since_tag(devkit, tag, base), vendored_paths())
    except Exception:
        return []


# One release a week, since 2026-12-28: a month had 73, and each opens an adoption PR in
# every project, 1,075 merged in that month.
RELEASE_EVERY = _dt.timedelta(days=7)
# The line in a commit's message that releases it now: a fix a broken project waits for.
RELEASE_NOW = re.compile(r"^Release:\s*now\s*$", re.MULTILINE | re.IGNORECASE)


def not_due(devkit: Path, tag: str, base: str, now: _dt.datetime) -> str:
    """Why what `base` owes waits for the weekly release, or "". For the two unattended
    callers alone, `--if-needed` and `fix_release.cut_release`; a person's click releases.

    An unreadable tag date holds nothing: a release too many costs less than none. A
    release whose run died part way is still due, since `tag` is the last one that landed.
    """
    made = _run(["git", "-C", str(devkit), "log", "-1", "--format=%ct", tag])
    stamp = (made.stdout or "").strip()
    if made.returncode != 0 or not stamp.isdigit():
        return ""
    due = _dt.datetime.fromtimestamp(int(stamp), _dt.UTC) + RELEASE_EVERY
    if now >= due:
        return ""
    log = _run(["git", "-C", str(devkit), "log", "--format=%B", f"{tag}..{base}"])
    if RELEASE_NOW.search(log.stdout or ""):
        return ""
    return f"releases are weekly; the next is due {due:%Y-%m-%d %H:%M} UTC"


def main_fallback(devkit: Path) -> str:
    """`FALLBACK_DEVKIT_REF` as `origin/main` currently has it, or "" if unreadable."""
    relative = release.NEW_PROJECT.relative_to(release.REPO_ROOT).as_posix()
    result = _run(["git", "-C", str(devkit), "show", f"origin/main:{relative}"])
    if result.returncode != 0:
        return ""
    return release.bump_fallback(result.stdout, "unused")[1] or ""


# `release_pr`'s state when `gh` could not answer: not "no PR".
UNKNOWN = "UNKNOWN"


def release_pr(devkit: Path, branch: str) -> tuple[int, str]:
    """`(number, state)` of the newest PR from `branch`; `(0, "")` when there is none,
    `(0, UNKNOWN)` when `gh` could not say.

    `gh pr list`, not `gh pr view`: `view` exits non-zero both for "no PR" and for a
    `gh` that failed, and on 2026-12-18 that failure read as "no PR" while #1114 had
    been open for seven hours, so this PC cut the release over it (d428e8a4).
    """
    listed = ["pr", "list", "--head", branch, "--state", "all", "--limit", "1"]
    data = _gh_json([*listed, "--json", "number,state"], devkit)
    if not isinstance(data, list):
        return 0, UNKNOWN
    row = data[0] if data and isinstance(data[0], dict) else {}
    return int(row.get("number") or 0), str(row.get("state") or "")


def open_release_pr(devkit: Path, branch: str) -> int:
    """The number of the open PR for `branch`, or 0 when there is none."""
    number, state = release_pr(devkit, branch)
    return number if state == "OPEN" else 0


def never_had_a_pr(devkit: Path, branch: str) -> bool:
    """Whether `branch` has never had a PR, open or closed. False when `gh` cannot say.

    The one state in which a pushed release branch is safe to open a PR from unasked:
    a closed PR is somebody's decision, and an unanswered question is not "never".
    """
    history = ["pr", "list", "--head", branch, "--state", "all", "--json", "number"]
    return _gh_json(history, devkit) == []


# How `resume_refusal` starts when the branch had a PR before this run touched it.
HAD_A_PR = "its PR is "


def resume_refusal(devkit: Path, version: str, state: str) -> str:
    """Why origin's branch for `version` must be prepared afresh; `""` to resume it.

    `state` is `release_pr`'s answer. `release.unresumable` says whether the branch is
    exactly the bump `prepare` would push; `never_had_a_pr` then makes sure the empty
    `state` was "no PR" and not a `gh pr view` that could not answer -- asked last, so
    a normal run, whose branch is not on origin yet, costs no second `gh` call.
    """
    if state:
        return f"{HAD_A_PR}{state}"
    why = release.unresumable(devkit, version, _run)
    if why or never_had_a_pr(devkit, release.branch_for(version)):
        return why
    return "gh cannot show that it never had a PR"


# `prepare_pr`'s number when another run owns this release: not a PR, and not a failure.
ANOTHER_RUN = -1
# How `prepare_pr`'s failure starts when `gh` could not say whether the release has a PR:
# the next pass asks again, as for any other GitHub failure.
NO_PR_ANSWER = "gh could not say whether a PR exists for"


def lost_the_push_race(devkit: Path, version: str, refusal: str, failure: str) -> bool:
    """Whether a `prepare` that failed saying `failure` lost to another run cutting the
    same release.

    `refusal` is `resume_refusal`'s answer from before the prepare: only a branch origin
    did not hold then, and holds now, was pushed by somebody else in between. On
    2026-10-11 two runs cut release/v0.11.58 within seconds; one opened #619 and carried
    the release through, while the other's push was rejected as `reference already
    exists` and filed a failure for a release that went out.

    A branch that was on origin *before* is a stranded or foreign push -- unless it now
    has an open PR. `prepare_pr` reuses a PR that was open when it asked, so one open now
    was opened while this run prepared: another run's. On 2026-12-01 the laptop pushed
    release/v0.11.113 seconds before this PC asked, so `resume_refusal` saw a branch
    with no PR yet and refused to resume it; this run's push was then rejected as
    non-fast-forward while the laptop's #947 carried the release (3a78acfa).

    And `gh` naming no PR is not "no other run". On 2026-12-16 release/v0.11.138 was
    refused the same way eight seconds after #1087 opened, and this still filed a failure
    (d4b76da0). So with no PR named and none known before, git answers: a push origin
    rejected, over a branch that is exactly the bump `prepare` makes, met another run's
    push. If that run has died, the next one resumes its branch (`resume_refusal`).
    """
    branch = release.branch_for(version)
    if refusal == release.NOT_ON_ORIGIN:
        return bool(release.pushed_to_origin(devkit, branch, _run))
    _, state = release_pr(devkit, branch)
    if state == "OPEN":
        return True
    if state or refusal.startswith(HAD_A_PR) or not job_claims.REJECTED.search(failure):
        return False
    return not release.unresumable(devkit, version, _run)


def prepare_outcome(number: int, failure: str) -> int:
    """`run_pipeline`'s exit code when `prepare_pr` returned no PR to drive.

    0 when another run owns the release -- driving its PR too would merge and tag twice
    -- or when GitHub or the network failed the step (`sweep.transient`): the next pass
    is the retry, and `fix_stall` files a pipeline that stops releasing. 019cb486: a
    `git push` of green into release/v0.11.145 that timed out after 300 s, filed as a
    harness defect no fixer could change. 2, the failed step, otherwise.
    """
    if number == ANOTHER_RUN:
        _say(
            f"{failure}; that run carries the release, so this one stops here -- its PR "
            "says which machine and job started it"
        )
        return 0
    if failure.startswith(NO_PR_ANSWER) or sweep.transient(failure):
        _say(f"{failure}; GitHub or the network failed it, so the next pass tries again")
        return 0
    print(f"release-pipeline: {failure}", file=sys.stderr)
    return 2


def reuse_green_pr(devkit: Path, number: int, branch: str, base: str) -> tuple[int, str]:
    """`prepare_pr` for an open PR cut from `green`: `(number, "")`, or `(0, why)`.

    Cut from a commit whose gate passed, and judged as that commit plus the bump:
    bringing main in would hand it main's red, which is what `green` is there to keep out
    of a release. But the green it was cut from may since have moved past a red it
    carried, so it is brought up to today's green (`release.bring_up_to`), never left on
    the old one.
    """
    _say(f"reusing the open prepare PR #{number} for {branch}, cut from green")
    ok, detail = release.bring_up_to(devkit, branch, base, _run)
    if not ok:
        return 0, f"could not bring #{number} up to {base}: {detail}"
    if detail:
        _say(detail)
    return number, ""


def prepare_pr(devkit: Path, version: str, base: str = release.MAIN) -> tuple[int, str]:
    """The prepare PR's number, pushing and opening it as needed; `(0, why)` on failure.

    Reuses an open PR; otherwise opens one for a branch an earlier run pushed and died
    before its PR (`resume_refusal` says when that branch is safe to reuse), and
    only failing both cuts the branch afresh off `base`. A branch whose PR was *closed*
    is never resumed: closing it was somebody's decision, and `prepare` refuses it out
    loud. `(ANOTHER_RUN, why)` when a concurrent run pushed the branch first.
    """
    branch = release.branch_for(version)
    number, state = release_pr(devkit, branch)
    if state == UNKNOWN:
        # Cutting afresh is right only when no PR exists, and unknown is not that.
        return 0, f"{NO_PR_ANSWER} {branch}"
    if state == "OPEN" and base == release.GREEN:
        return reuse_green_pr(devkit, number, branch, base)
    if state == "OPEN":
        _say(f"reusing the open prepare PR #{number} for {branch}")
        # A PR left open by an earlier run carries the main it was cut from. Its gate
        # judges that tree, so a red since fixed on main stays red there for good (#762).
        refreshed = _run(["gh", "pr", "update-branch", str(number)], cwd=devkit)
        if refreshed.returncode != 0:
            detail = (refreshed.stderr or refreshed.stdout).strip()
            return 0, f"could not bring #{number} up to date with main: {detail}"
        return number, ""
    if not (refusal := resume_refusal(devkit, version, state)):
        _say(f"{branch} is on origin with no PR -- an earlier run stopped before opening it")
    else:
        _say(f"preparing {branch} from {base}")
        ok, detail = release.prepare(devkit, version, _run, _say, base)
        if not ok and lost_the_push_race(devkit, version, refusal, detail):
            return ANOTHER_RUN, f"another run pushed {branch} while this one prepared it"
        if not ok:
            return 0, f"prepare failed: {detail}"
    created = _run(
        [
            "gh",
            "pr",
            "create",
            "--base",
            "main",
            "--head",
            branch,
            "--title",
            f"Release {version}",
            "--body",
            PR_BODY.format(version=version, expected=EXPECTED_RED_TEST, origin=started_by()),
        ],
        cwd=devkit,
    )
    if created.returncode != 0:
        return 0, f"pushed {branch} but the PR failed: {(created.stderr or created.stdout).strip()}"
    number = pr_number_from_url(created.stdout) or open_release_pr(devkit, branch)
    if not number:
        return 0, f"opened a PR for {branch} but could not read its number"
    _say(f"opened PR #{number}")
    return number, ""


def wait_for_checks(devkit: Path, number: int) -> None:
    """Block until every check on `number` has settled.

    One blocking call rather than a poll loop, per the CI-waiting rule -- and without
    `--fail-fast`, which is the flag that looks right here and is not: this gate is
    *expected* to go red, and failing fast would return before the other jobs report,
    leaving `gate_verdict` to judge a partial rollup.

    Its exit code is deliberately ignored. A red gate is a normal outcome here and the
    verdict is read from the rollup afterwards; the only thing being waited on is that
    nothing is still running.
    """
    start = time.monotonic()
    watch = ["gh", "pr", "checks", str(number), "--watch"]
    watch += ["--interval", str(WATCH_INTERVAL_SECONDS)]
    while True:
        # `gh` exits 1 for "some checks failed" (settled -- done waiting), for "no checks
        # reported on this branch" (the gate has not been queued yet) and for a refused
        # API call (rate limit, network). The rollup says which.
        if _run(watch, cwd=devkit, capture=False).returncode == 0:
            return
        # A non-empty rollup is not proof the wait is over: the losing side of the
        # enqueue race sees the checks appear *as* it gives up, so the rollup that
        # ends the retry is the one that is still running. Returning on it hands
        # `gate_verdict` a PENDING gate, which is a WAIT, which stops the release --
        # that is what stranded #256. Only a settled rollup ends the wait.
        progress = gate_progress(pr_rollup(devkit, number))
        if progress == SETTLED:
            return
        # Only "no checks yet" is the brief race; a gate running or a read refused is
        # waited out, or the 180 s go on refusals and the gate is judged mid-run. A
        # running gate whose `--watch` still exited was most likely refused too, so it
        # gets the refusal's interval, not the race's.
        queued = progress == ABSENT
        limit = CHECKS_APPEAR_TIMEOUT if queued else GH_REFUSED_TIMEOUT
        if time.monotonic() - start > limit:
            return
        time.sleep(CHECKS_APPEAR_INTERVAL if queued else GH_REFUSED_INTERVAL)


SETTLED, ABSENT, RUNNING, UNREADABLE = "settled", "absent", "running", "unreadable"


def gate_progress(rollup: Sequence[dict] | None) -> str:
    """Where a PR's gate is, from its rollup: `UNREADABLE` when `gh` could not read it,
    `ABSENT` with no check reported yet, `RUNNING` while any is, else `SETTLED`."""
    if rollup is None:
        return UNREADABLE
    if not rollup:
        return ABSENT
    return RUNNING if gate_state(rollup).state == "PENDING" else SETTLED


def rate_limited(words: str) -> bool:
    """True when `gh`'s words are GitHub refusing the call for its rate limit, which the
    next hour lifts, rather than refusing the request itself."""
    return "rate limit" in words.lower()


def read_rollup(devkit: Path, number: int) -> tuple[list[dict] | None, str]:
    """`(rollup, "")`, or `(None, gh's words)` when `gh` could not answer.

    An unreadable rollup is not an empty one. On 2026-12-18 GitHub's GraphQL rate limit
    refused this read after #1114's gate had run, and the empty list it used to become
    was judged NONE: "a PR opened by a token gets no gate", about a gate that had run.
    """
    argv = ["gh", "pr", "view", str(number), "--json", "statusCheckRollup"]
    result = _run(argv, cwd=devkit)
    words = (result.stderr or result.stdout or "").strip()
    if result.returncode != 0:
        return None, words.splitlines()[-1] if words else f"gh exit {result.returncode}"
    try:
        data = json.loads(result.stdout or "null")
    except json.JSONDecodeError:
        return None, "gh printed no JSON"
    if not isinstance(data, dict):
        return None, "gh printed no JSON object"
    rollup = data.get("statusCheckRollup")
    if not isinstance(rollup, list):
        return [], ""
    return [entry for entry in rollup if isinstance(entry, dict)], ""


def pr_rollup(devkit: Path, number: int) -> list[dict] | None:
    """The PR's checks; None when `gh` could not read them (see `read_rollup`)."""
    return read_rollup(devkit, number)[0]


# How long the read after the wait is retried when `gh` cannot answer: long enough for a
# network blip, short enough not to hold a scheduled job. A rate limit that outlasts it
# stops the release under its own name, and the next run resumes the open PR.
ROLLUP_READ_TIMEOUT = 300.0
ROLLUP_READ_INTERVAL = 30.0


def settled_rollup(devkit: Path, number: int) -> tuple[list[dict] | None, str]:
    """`read_rollup`, retried until it answers or `ROLLUP_READ_TIMEOUT` passes --
    `GH_REFUSED_TIMEOUT` while GitHub refuses it for its rate limit."""
    start = time.monotonic()
    while True:
        rollup, error = read_rollup(devkit, number)
        limit = GH_REFUSED_TIMEOUT if rate_limited(error) else ROLLUP_READ_TIMEOUT
        if rollup is not None or time.monotonic() - start > limit:
            return rollup, error
        _say(f"could not read #{number}'s checks ({error}); retrying")
        time.sleep(ROLLUP_READ_INTERVAL)


def merge_release_pr(devkit: Path, number: int, version: str) -> str:
    """Merge `number`: "" once GitHub says it merged, else `gh`'s words. A merge GitHub
    refuses for its rate limit is asked again until `GH_REFUSED_TIMEOUT` passes: the
    gate it waited minutes for has passed, and a stop throws that away (ae45afc9)."""
    start = time.monotonic()
    while True:
        merged = _run(merge_argv(number, version), cwd=devkit)
        # The PR's own state is the authority on whether the merge happened: a merge
        # whose answer was lost, or one another run made, still counts.
        if pr_merged(devkit, number):
            # Best effort: a branch already gone (auto-delete on merge) is not a failure.
            _run(delete_branch_argv(version), cwd=devkit)
            return ""
        words = (merged.stderr or merged.stdout or "").strip()
        if not rate_limited(words) or time.monotonic() - start > GH_REFUSED_TIMEOUT:
            return words or f"gh exit {merged.returncode}"
        _say(f"merge of #{number} refused ({words.splitlines()[-1]}); retrying")
        time.sleep(GH_REFUSED_INTERVAL)


def failed_run_id(devkit: Path, rollup: Sequence[dict], job: str = GATE_TEST_JOB) -> int:
    """The Actions run id behind the failing `job`, read from its details URL."""
    for check in rollup:
        if str(check.get("name") or "") != job:
            continue
        match = re.search(r"/runs/(\d+)", str(check.get("detailsUrl") or ""))
        if match:
            return int(match.group(1))
    return 0


def download_failing_tests(devkit: Path, run_id: int) -> list[str]:
    """The tests named in the run's `test-failures` artifact; [] when unreadable.

    An unreadable artifact is not treated as "no failures" by the caller --
    `gate_verdict` refuses on an empty list, because "the suite named nothing" and
    "nobody could look" are the same evidence from here and only one of them is safe.
    """
    if not run_id:
        return []
    with tempfile.TemporaryDirectory(prefix="devkit-gate-") as tmp:
        result = _run(
            ["gh", "run", "download", str(run_id), "-n", GATE_TEST_ARTIFACT, "-D", tmp],
            cwd=devkit,
        )
        if result.returncode != 0:
            return []
        texts = [
            path.read_text(encoding="utf-8", errors="replace") for path in Path(tmp).rglob("*.log")
        ]
    return failing_test_names("\n".join(texts))


def newest_workflow_run(devkit: Path, workflow: str = RELEASE_WORKFLOW) -> int:
    data = _gh_json(
        ["run", "list", "--workflow", workflow, "--limit", "1", "--json", "databaseId"], devkit
    )
    if isinstance(data, list) and data and isinstance(data[0], dict):
        return int(data[0].get("databaseId") or 0)
    return 0


def tag_run_in_flight(devkit: Path) -> int:
    """The `release.yml` run still going, or 0; 0 too where `gh` cannot say.

    A bump on main with no tag reads as a release to resume, and is one just as much
    while another run's tag workflow is testing the commit: the job fires at 02:00 on
    every workstation, and that gap has neither a PR nor a tag to see (28102da8)."""
    runs = _gh_json(
        [
            "run",
            "list",
            "--workflow",
            RELEASE_WORKFLOW,
            "--limit",
            "5",
            "--json",
            "databaseId,status",
        ],
        devkit,
    )
    for run in runs if isinstance(runs, list) else []:
        if isinstance(run, dict) and run.get("status") != "completed":
            return int(run.get("databaseId") or 0)
    return 0


def release_tag_commit(devkit: Path, version: str) -> str:
    """The commit `version`'s tag names (`release.release_commit`), read off main after
    a fetch: the bump on top of `green` the release PR merged. "" when no release commit
    is found, and the tag workflow tags main's tip as it always did -- whose suite, run
    on that commit before any push, still refuses a red one."""
    _run(["git", "-C", str(devkit), "fetch", "--quiet", "origin"])
    log = _run(
        [
            "git",
            "-C",
            str(devkit),
            "log",
            "--first-parent",
            f"--format={release.RELEASE_LOG_FORMAT}",
            f"-{release.RELEASE_LOG_DEPTH}",
            release.MAIN,
        ]
    )
    return release.release_commit(log.stdout or "", version) if log.returncode == 0 else ""


def tag_inputs(version: str, commit: str) -> list[str]:
    """The `-f` inputs of the tag dispatch; `commit` only when there is one to name."""
    named = ["-f", f"inputs[commit]={commit}"] if commit else []
    return ["-f", f"inputs[version]={version}", "-f", "inputs[phase]=tag", *named]


def tag_dispatch_argv(version: str, commit: str) -> list[str]:
    """The tag dispatch, on REST like the merge before it (`PULLS_PATH`).

    `gh workflow run` with no `--ref` asks GraphQL for the default branch first, and on
    2026-12-24 that quota was spent: v0.11.160's PR had merged and its tag was refused with
    "unable to determine default branch" (29a15417)."""
    return [
        "gh",
        "api",
        "-X",
        "POST",
        f"repos/{{owner}}/{{repo}}/actions/workflows/{RELEASE_WORKFLOW}/dispatches",
        "-f",
        f"ref={release.MAIN.removeprefix('origin/')}",
        *tag_inputs(version, commit),
    ]


def dispatch_tag_workflow(devkit: Path, version: str, commit: str = "") -> tuple[int, str]:
    """Dispatch `release.yml phase=tag` at `commit` and return `(run_id, error)`.

    The tag is pushed **by the workflow**, never from here. `git_policy` refuses a
    hand-pushed release tag outright, and the reason is the point rather than the
    obstacle: the workflow stages the tag locally, runs lint and the full suite against
    that exact commit, and pushes only then. A tag is what every consumer pins, so it
    is the one ref that must name a commit whose suite passed *as tagged*.
    """
    before = newest_workflow_run(devkit)
    dispatch = _run(tag_dispatch_argv(version, commit), cwd=devkit)
    if dispatch.returncode != 0:
        return 0, (dispatch.stderr or dispatch.stdout).strip()
    deadline = time.monotonic() + RUN_DISCOVERY_TIMEOUT
    while time.monotonic() < deadline:
        current = newest_workflow_run(devkit)
        if current and current != before:
            return current, ""
        time.sleep(RUN_DISCOVERY_INTERVAL)
    return 0, f"{RELEASE_WORKFLOW} was dispatched but no new run appeared to watch"


# --- the pipeline ------------------------------------------------------------


def _say(message: str) -> None:
    print(f"release-pipeline: {message}", flush=True)


def _stop(message: str) -> int:
    print(f"release-pipeline: STOPPED -- {message}", file=sys.stderr)
    return 1


def push_tag(devkit: Path, version: str) -> int | None:
    """Have `release.yml` tag `version` and see it through: None once it did, else the
    code the pipeline ends on -- 0 when another run got there first."""
    commit = release_tag_commit(devkit, version)
    at = commit[:12] if commit else f"{release.MAIN}, no release commit being found"
    _say(f"dispatching {RELEASE_WORKFLOW} phase=tag at {at} -- it tests that commit first")
    run_id, error = dispatch_tag_workflow(devkit, version, commit)
    if error:
        print(f"release-pipeline: {error}", file=sys.stderr)
        return 2
    watched = _run(["gh", "run", "watch", str(run_id), "--exit-status"], cwd=devkit, capture=False)
    if watched.returncode != 0:
        # Two runs dispatched in the same seconds both pass `tag_run_in_flight`, and the
        # slower fails on "releases are immutable" with the release it wanted cut.
        if not tag_missing(devkit, version):
            _say(f"run {run_id} failed, but another run pushed {version} -- leaving the rest to it")
            return 0
        return _stop(
            f"the tag workflow failed -- {version} was NOT pushed. "
            f"`gh run view {run_id} --log-failed` has the reason."
        )

    if missing := tag_missing(devkit, version):
        return _stop(missing)
    _say(f"{version} is tagged; {regate_default_branch(devkit)}.")
    return None


def merge_argv(number: int, version: str) -> list[str]:
    """How the release PR merges: a merge commit, never a squash, so the commit the tag
    names -- the bump on top of `green` -- is in main's history and `git describe`
    there finds it. Its subject is the squash's would have been, which is what every
    reader of a release commit matches (`fix_revert.RELEASE_SUBJECT`, the newest-tag
    test's `_release_subject`)."""
    subject = f"Release {version} (#{number})"
    return [
        "gh",
        "api",
        "-X",
        "PUT",
        f"{PULLS_PATH}/{number}/merge",
        "-f",
        "merge_method=merge",
        "-f",
        f"commit_title={subject}",
    ]


# The release PR's merge and the read of its state go to REST, never GraphQL: `gh pr
# merge` and `gh pr view` spend the GraphQL quota that the gate's own `--watch` and the
# pass's checks spend, and on 2026-12-19 #1175's gate passed and its merge was refused for
# thirty minutes on "GraphQL: API rate limit already exceeded" (6de766a4). REST's core
# quota is separate, and answered while GraphQL refused (504560ae). gh fills
# `{owner}/{repo}` from the checkout it runs in; the argv goes to no shell.
PULLS_PATH = "repos/{owner}/{repo}/pulls"


def pr_merged(devkit: Path, number: int) -> bool:
    """Whether GitHub says `number` merged, read on REST."""
    state = _gh_json(["api", f"{PULLS_PATH}/{number}"], devkit)
    return isinstance(state, dict) and state.get("merged") is True


def delete_branch_argv(version: str) -> list[str]:
    """The merged release branch's delete, on REST like the merge (`PULLS_PATH`)."""
    ref = release.branch_for(version)
    return ["gh", "api", "-X", "DELETE", f"repos/{{owner}}/{{repo}}/git/refs/heads/{ref}"]


def prepare_and_merge(devkit: Path, version: str, base: str) -> int | None:
    """Steps 2-6: the release PR cut off `base`, its gate read, and its merge; None once
    it merged, else the code the pipeline ends on."""
    number, failure = prepare_pr(devkit, version, base)
    if number <= 0:
        return prepare_outcome(number, failure)

    _say(f"waiting for the gate on #{number} (one blocking call; this takes minutes)")
    wait_for_checks(devkit, number)
    rollup, error = settled_rollup(devkit, number)
    if rollup is None:
        return _stop(f"not merging #{number} -- could not read its checks: {error}")
    gate = gate_state(rollup)
    failing = (
        download_failing_tests(devkit, failed_run_id(devkit, rollup))
        if gate.state == "FAILED"
        else []
    )
    verdict, reason = gate_verdict(gate, failing)
    _say(f"gate {gate.state}: {reason}")
    if verdict != VERDICT_PROCEED:
        return _stop(f"not merging #{number} -- {reason}")

    failure = merge_release_pr(devkit, number, version)
    if failure:
        print(f"release-pipeline: merge of #{number} failed: {failure}", file=sys.stderr)
        return 2
    _say(f"merged #{number}")
    return None


def run_pipeline(
    devkit: Path,
    version: str,
    adopt: bool,
    root: Path | None,
    projects: Sequence[str] = (),
) -> int:
    """Execute the release. 0 done, 1 refused, 2 a step failed. `root` is the projects
    root the adoption pass is handed; None leaves it to resolve its own."""
    if main_fallback(devkit) == version:
        # Resumable: the prepare PR has already merged, so the bump is on main and only
        # the tag is missing. Re-running the task after a network failure at step 7
        # should finish the release, not refuse it as half-done.
        _say(f"{release.FALLBACK_CONST} already names {version} on main -- skipping to the tag")
        if another := tag_run_in_flight(devkit):
            _say(f"{RELEASE_WORKFLOW} run {another} is already at it -- leaving the rest to that")
            return 0
    elif (ended := prepare_and_merge(devkit, version, release_base(devkit))) is not None:
        return ended

    if (ended := push_tag(devkit, version)) is not None:
        return ended

    if not adopt:
        _say("skipping adoption (--no-adopt); consumers stay on the previous release")
        return 0
    scope = adoption_scope(projects)
    _say(f"opening an adoption PR in {', '.join(projects) if projects else 'every consumer'}")
    command = [
        # Not `sys.executable`: under the scheduled pass that is `pythonw.exe`, and
        # Windows ignores `CREATE_NO_WINDOW` for a GUI-subsystem child -- leaving the
        # upgrade pass console-less, which is what makes every `git` beneath it open a
        # window of its own. See `sweep.console_python`.
        sweep.console_python(),
        str(SCRIPTS_DIR / "upgrade-project.py"),
        scope,
        "--yes",
        "--devkit",
        str(devkit),
    ]
    if root is not None:
        command += ["--root", str(root)]
    upgrade = upgrade_module()
    # Emptied first, so a pass that dies before writing its own leaves nothing that
    # `adoption_outcome` could read as the previous run's verdict.
    upgrade.write_artifact(upgrade.REPO_ROOT, "")
    adopted = _run(command, cwd=devkit, capture=False)
    return adoption_outcome(
        version, scope, adopted.returncode, read_text(upgrade.REPO_ROOT / upgrade.ARTIFACT)
    )


def release_claim_id(version: str) -> str:
    """The job claim a run cutting `version` holds (`claimed`), which the fix pass reads to
    tell a release PR with a live run from one whose run died (`fix_release`)."""
    return f"release-{version}"


def claimed(devkit: Path, version: str, host: str, cut: Callable[[], int]) -> int:
    """`cut()`'s exit code, run only where `host` holds `version`'s claim; 0 when another
    PC holds it.

    Every PC's fix pass and nightly job starts this pipeline off the same `green`, within
    seconds of each other, and a release has no PR to see until one has pushed. Reading
    the loser's failure afterwards missed twice (3a78acfa, d4b76da0), so the second run
    never starts. A claim that cannot be made fails open: `lost_the_push_race` is behind
    it, and a release held for a push problem strands every consumer. A run that did not
    finish gives its claim back, so the next one, on any PC, need not wait out the TTL.
    """
    git = sweep.git_for(devkit)
    claim_id = release_claim_id(version)
    attempt = job_claims.claim(git, claim_id, job_claims.RELEASE, host)
    if attempt.outcome == job_claims.LOST:
        _say(f"{attempt.holder or 'another PC'} is already cutting {version}; leaving it to that")
        return 0
    if not attempt.won:
        _say(f"could not claim {version} ({attempt.said}); cutting it unclaimed")
    code = 2
    try:
        code = cut()
    finally:
        if attempt.won and code != 0:
            job_claims.release(git, claim_id, host)
    return code


def read_text(path: Path) -> str:
    """`path`'s text, or "" when it cannot be read."""
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


# Not "everywhere": a project this PC has no checkout of is adopted by a PC that has one
# (`fix_release.retry_adoptions`).
ADOPTED_HERE = "up for adoption in every checkout on this PC"


def adoption_outcome(version: str, scope: str, code: int, artifact: str) -> int:
    """The exit code of a release run whose adoption pass exited `code`.

    **Main moving on while the release was cut is not a failure of this run.**
    `upgrade-project.py` exits 1 when devkit main carries a vendored change the new tag
    does not, and that is routine here: a PR merged between the release PR and the
    adoption is untagged by construction. On 2026-10-11 #629 merged while v0.11.62 was
    cut, every consumer's adoption PR opened, and the run was filed as a failed
    scheduled job anyway. The next `--if-needed` run cuts the release that change
    needs, so the warning is said and the run succeeds. An `--all` adoption already
    exits 0 on it (`upgrade-project.run_code`), so the artifact is read whatever the code.
    """
    if code in (0, 1) and upgrade_module().owes_only_a_release(artifact):
        _say(
            f"{version} released and {ADOPTED_HERE}. Main moved on while it "
            "was cut, so it carries vendored changes no tag delivers yet (logs/upgrade.log "
            "names them); the next `--if-needed` run releases them."
        )
        return 0
    if code == 0:
        _say(f"{version} released and {ADOPTED_HERE}.")
        return 0
    if upgrade_module().waits_only_on_github(artifact):
        # A GitHub outage past every retry (8a1e0b41): the daily upgrade job adopts what
        # has no PR yet, and is filed if GitHub is still failing then.
        _say(
            f"{version} is released; GitHub failed to open some adoption PRs "
            "(logs/upgrade.log names them), and the next daily upgrade run opens them."
        )
        return 0
    # Not a release failure: the release is cut and tagged. Adoption is a separate
    # per-consumer act with its own artifact, and `logs/upgrade.log` says which.
    return _stop(
        f"{version} is released, but the adoption pass exited {code} "
        f"-- see logs/upgrade.log, then re-run `upgrade-project.py {scope} --yes`"
    )


PR_BODY = """Bumps `FALLBACK_DEVKIT_REF` to `{version}` so a project generated before the
tag exists still pins something resolvable.

Opened by `scripts/release-pipeline.py`. **`{expected}` is expected to fail on this PR**
— it compares the constant against `git describe --tags`, and `{version}` is not tagged
until this merges. The pipeline verifies that it is the *only* failure before merging.

{origin}
"""

# `log-wrap.py`'s `JOB_ENV`, spelled here because a hyphenated script is not importable;
# a test holds the two spellings together.
JOB_ENV = "DEVKIT_JOB"


def started_by(env: Mapping[str, str] | None = None) -> str:
    """The machine and the job that started this run, as one sentence. Pure given `env`.

    A run's `log-wrap.py` record stays in the `logs/` of the machine it ran on. On
    2026-10-11 release/v0.11.58 was cut and #619 opened by a run that left no record
    on the machine reading the ledger -- the nightly job there lost the push race to
    it -- and nothing said which machine or job it was. The release PR is the one thing
    every machine can read, so it carries the answer.
    """
    source = os.environ if env is None else env
    job = (source.get(JOB_ENV) or "").strip()
    by = f"the `{job}` job" if job else "hand (no `log-wrap.py` job named it)"
    return f"Started on `{harness_events.host_name(source)}` by {by}."


def build_parser() -> argparse.ArgumentParser:
    """The CLI, built separately so a test can parse a command line without running it.

    `upgrade-project.py` quotes this script's invocation at whoever reads its artifact,
    and a remedy printed in one file and implemented in another is the pairing that
    goes stale silently -- nothing runs the sentence.
    `test_the_remedy_upgrade_project_prints_is_this_scripts_cli` runs it here.
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "level",
        nargs="?",
        default="patch",
        help="patch, minor, major, or an explicit vX.Y.Z",
    )
    parser.add_argument("--devkit", type=Path, default=REPO_ROOT, help=argparse.SUPPRESS)
    parser.add_argument(
        "--root", type=Path, default=None, help="the projects root for the adoption pass"
    )
    parser.add_argument(
        "--projects",
        default="",
        help=(
            "comma-delimited consumer names to open adoption PRs in. Omitted means every consumer"
        ),
    )
    parser.add_argument(
        "--no-adopt",
        dest="adopt",
        action="store_false",
        help="cut the release but do not open the consumers' adoption PRs",
    )
    parser.add_argument(
        "--if-needed",
        action="store_true",
        help=(
            "do nothing, successfully, unless main carries a vendored or published-channel "
            "change no tag delivers. The scheduled pass runs with this; a click does not"
        ),
    )
    apply_mode = parser.add_mutually_exclusive_group()
    apply_mode.add_argument("--dry-run", dest="dry_run", action="store_true", default=True)
    apply_mode.add_argument("--yes", dest="dry_run", action="store_false")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)

    projects = upgrade_module().project_selection(args.projects)

    if _run(["gh", "--version"]).returncode != 0:
        print(
            "release-pipeline: `gh` is not on PATH; this needs it for every step", file=sys.stderr
        )
        return 2

    _run(["git", "-C", str(args.devkit), "fetch", "--tags", "--quiet", "origin"])
    try:
        tags = existing_tags(args.devkit)
    except RuntimeError as exc:
        print(f"release-pipeline: could not read devkit's tags: {exc}", file=sys.stderr)
        return 2
    version, refusal = next_version(tags, args.level)
    if refusal:
        print(f"release-pipeline: {refusal}", file=sys.stderr)
        return 2

    if args.if_needed:
        current = newest_release(tags)
        owed = release_needed(args.devkit, current) if current else []
        if current and not owed:
            # Exit 0 and say so. A scheduled job that declined to act and a scheduled
            # job that never fired look identical in `schtasks`, so the quiet night has
            # to be a sentence in the artifact rather than an absence of one.
            print(
                f"release-pipeline: nothing to release -- every change on green since "
                f"{current} is devkit's own (docs, tests, generator). A consumer can "
                f"already reach everything {current} delivers."
            )
            return 0
        base = release_base(args.devkit)
        now = _dt.datetime.now(_dt.UTC)
        if current and (why := not_due(args.devkit, current, base, now)):
            print(f"release-pipeline: nothing released -- {len(owed)} change(s) owed; {why}")
            return 0
        reason = (
            "no release tag exists yet, so nothing is deliverable"
            if not current
            else f"{len(owed)} change(s) {current} cannot deliver: {', '.join(owed)}"
        )
        print(f"release-pipeline: releasing because {reason}")

    print(f"release-pipeline: {version} ({args.level}). {started_by()}")
    for index, step in enumerate(plan_steps(version, args.adopt, projects), 1):
        print(f"  {index}. {step}")
    if args.dry_run:
        print("\nDry run -- nothing was changed. Re-run with --yes to apply.")
        return 0
    print()
    # The release commit runs pre-commit from an unelevated nightly job, and a clone an
    # elevated session left in the store failed it before any hook ran (v0.11.26).
    healed = precommit_store.say_healed(precommit_store.heal())
    if healed:
        print(f"release-pipeline: {healed}")
    # `--root` is handed to the adoption pass as given; None leaves it to resolve its own.
    return claimed(
        args.devkit,
        version,
        harness_events.host_name(),
        lambda: run_pipeline(args.devkit, version, args.adopt, args.root, projects),
    )


if __name__ == "__main__":
    utf8_console.pin()
    sys.exit(main())
