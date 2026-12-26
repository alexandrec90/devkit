#!/usr/bin/env python3
"""Install what merged, within the half hour, whether or not anyone is at the PC.

A project whose default branch carries something that has to be *installed* on this PC
to take effect -- a helper copied out of the checkout, a service registered -- says how
in `scripts/deploy.py` (`CONTRACT`). A merge installs nothing by itself, and the local
end-to-end tier that used to do it waits for an idle PC and for a checkout on its
default branch: tvshell's Kodi-crash fix once sat merged and uninstalled for a day of TV
watching, because the PC was "in use" every fire and the checkout was on a person's
branch.

So `e2e-pass.py run --due` calls `deploy_all` **before** its idle check, on every fire:

- **Only origin's tip, never the checkout.** The contract runs in a detached tree cut at
  `origin/<default>` (`path_for`), so a person's branch or dirty checkout neither blocks
  it nor is installed by it. The prefix is this module's own, not `disposable_tree`'s,
  whose sweep belongs to the medium tier running beside this one.
- **Once per tip** (`is_due`). The verdict is `logs/deploy/<project>/result.json`, the
  script's output beside it; a red one is tried again after `RETRY`, sooner if the tip
  moves.
- **A red deploy reaches a fixer** (`collect`): a `fix_plan.LOCAL` of workflow
  `fix_plan.DEPLOY`, which the fix pass reads beside the local tiers. It once relied on
  the e2e tier reading the installed state and going red, which pathswitch's does not:
  its deploy, which needs an administrator, failed on every fire from 2026-12-16 with
  nothing sent at it, and robo QA was sent to use an install three merges old
  (26344b11). Robo QA waits on a red deploy for the same reason (`robo_qa.tier_shas`).
  A deploy that needs an administrator is installed by that fixer over SSH, whose login
  is one: this job never runs merged code elevated. The pass deploys an old red again
  right before it sends that fixer (`recheck`), and sends none when it now passes.
- **A contract may say "not now"** by exiting with the code in `DEVKIT_DEPLOY_LATER`:
  nothing is recorded, so the next fire asks again. tvshell's merged helper replaced a
  branch's in the middle of a live try on the TV (9d3cd93d). How long a try holds a merge
  off is the project's to bound.
- **Optional.** A project with no `scripts/deploy.py` on origin is not asked for one.

The contract runs under the machine's console Python with `DEVKIT_DEPLOY=1`, cwd the
tree, and must be safe while someone is using the PC: this is its whole point. It runs
at normal priority (`NORMAL_PRIORITY`), not the scheduled task's below-normal one, so a
program it leaves running is not starved.

Tested in `tests/test_deploy_merged.py`.
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterable, Iterator
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Protocol

sys.path.insert(0, str(Path(__file__).resolve().parent))
import disposable_tree
import e2e_results
import fix_plan
import sweep
import task_branch as tb
import worktree

REPO_ROOT = Path(__file__).resolve().parents[1]

CONTRACT = e2e_results.DEPLOY_CONTRACT
ENV_FLAG = "DEVKIT_DEPLOY"
# The exit code by which a contract says "not now", handed to it rather than agreed on, so
# one run by hand or by an older devkit has no way to defer and installs as it always did.
LATER_ENV = "DEVKIT_DEPLOY_LATER"
LATER = 75
RUN_ENV = {ENV_FLAG: "1", LATER_ENV: str(LATER), "PYTHONUTF8": "1"}
# Every devkit task is registered at Task Scheduler priority 7, below normal, and a
# Windows child inherits a below-normal class unless its creator names one. A deploy
# that starts a long-running program -- tvshell's tray helper -- left it below normal
# after every merge, frozen 5-49 s under load. Naming the class here resets the whole
# tree the contract starts; zero off Windows, where there is nothing to reset.
NORMAL_PRIORITY: int = getattr(subprocess, "NORMAL_PRIORITY_CLASS", 0)
PREFIX = "deploy-"
RESULTS_DIR = Path("logs") / "deploy"
TIMEOUT = 30 * 60.0
RETRY = _dt.timedelta(hours=1)
# How old a red is before `recheck` runs the deploy again ahead of a fixer, and the
# longest that run may take: it happens inside the fix pass, whose whole reserve past its
# send deadline is five minutes (`fix-pass.SEND_RESERVE_SECONDS`), a launch included.
RECHECK_AFTER = _dt.timedelta(minutes=5)
RECHECK_TIMEOUT = 2 * 60.0
# How long a recheck cut short there may take to answer that its first run did install.
RECHECK_AGAIN = 45.0
# The scheduled job outwaits a recheck; a lock older than any deploy is a dead holder's.
LOCK_WAIT = RECHECK_TIMEOUT + RECHECK_AGAIN + 60.0
LOCK_STALE = TIMEOUT + 5 * 60.0
# The failure-artifact rule's pointer, and how much of the file it names is kept.
DETAILS_IN = re.compile(r"\bdetails in\s+(\S+)", re.I)
KEPT_LIMIT = 64 * 1024

PASSED = "passed"
FAILED = "failed"
DEPLOYING = "deploying"  # only ever `recheck`'s answer, never recorded

Git = sweep.Git
Runner = Callable[..., object]


@dataclass(frozen=True)
class Deployed:
    project: str
    sha: str
    status: str
    finished: str
    reason: str = ""
    # A red one's: when this project last deployed cleanly here; "" when not known.
    last_passed: str = ""


def result_path(project: str, root: Path = REPO_ROOT) -> Path:
    return root / RESULTS_DIR / project / "result.json"


def read(project: str, root: Path = REPO_ROOT) -> Deployed | None:
    try:
        data = json.loads(result_path(project, root).read_text(encoding="utf-8"))
        return Deployed(**data)
    except (OSError, ValueError, TypeError):
        return None


def write(result: Deployed, output: str, root: Path = REPO_ROOT) -> Path:
    path = result_path(result.project, root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(result), indent=2) + "\n", encoding="utf-8")
    (path.parent / "output.log").write_text(output, encoding="utf-8")
    return path


def is_due(last: Deployed | None, tip: str, now: _dt.datetime) -> bool:
    """Whether `tip` is owed a deploy: never tried there, or red there an hour ago. A
    tip that could not be read is owed nothing."""
    if not tip:
        return False
    if last is None or last.sha != tip:
        return True
    if last.status != FAILED:
        return False
    try:
        return now - _dt.datetime.fromisoformat(last.finished) >= RETRY
    except (ValueError, TypeError):
        return True


def passed_before(last: Deployed | None) -> str:
    """When the newest clean deploy up to `last` finished: what a red one after it keeps."""
    if last is None:
        return ""
    return last.finished if last.status == PASSED else last.last_passed


def green_at(result: Deployed) -> str:
    """`last_passed` as the UTC stamp `fix_plan.Failure.green_at` is compared as; "" when
    there is none."""
    return e2e_results.utc(result.last_passed)


def last_clean(projects: Iterable[str], root: Path = REPO_ROOT) -> dict[str, str]:
    """When each of `projects` last deployed cleanly on this machine, a UTC stamp; one
    with no record, or never clean, is left out."""
    stamps = {name: e2e_results.utc(passed_before(read(name, root))) for name in projects}
    return {name: stamp for name, stamp in stamps.items() if stamp}


def is_deploy_red(signature: object, project: str) -> bool:
    """Whether a dispatch-ledger entry's `signature` is a red deploy of `project`, as
    `signature_of` words it, whatever the reason."""
    lines = signature if isinstance(signature, list | tuple) else ()
    return any(str(line).startswith(f"{project}: {CONTRACT} failed") for line in lines)


def path_for(checkout: Path, sha: str) -> Path:
    return disposable_tree.aw.default_root(checkout) / f"{PREFIX}{sha[:12]}"


def clear_leftovers(checkout: Path, runner: Runner) -> None:
    """Remove what a killed run of this module left. Only this module cuts the prefix,
    and only under `deploy_lock`, so none of them is in use."""
    root = disposable_tree.aw.default_root(checkout)
    for tree in sorted(root.glob(f"{PREFIX}*")) if root.is_dir() else []:
        disposable_tree.destroy(checkout, tree, runner)


def kept_details(output: str, tree: Path) -> str:
    """Each file inside `tree` that `output` points at ("details in <file>"), appended
    under a header naming it, since the tree is destroyed before any fixer reads the
    output: pathswitch's deploy said only "details in ...\\logs\\deploy.json", and its
    fixer had to reproduce the failure to learn it needed an administrator (6a24fd0f)."""
    kept = ""
    root = tree.resolve()
    for match in DETAILS_IN.finditer(output):
        named = Path(match.group(1).rstrip(".,;:'\")"))
        path = (named if named.is_absolute() else tree / named).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        cut = "\n[cut]" if len(text) > KEPT_LIMIT else ""
        kept += f"\n--- {path.relative_to(root).as_posix()} ---\n{text[:KEPT_LIMIT]}{cut}\n"
    return kept


def run_contract(
    checkout: Path, tip: str, runner: Runner, timeout: float = TIMEOUT
) -> tuple[int, str]:
    """`(exit code, output)` of `CONTRACT` in a tree at `tip`, the tree gone afterwards.
    The caller holds `deploy_lock`."""
    clear_leftovers(checkout, runner)
    tree = path_for(checkout, tip)
    tree.parent.mkdir(parents=True, exist_ok=True)
    add = ("worktree", "add", "--quiet", "--force", "--force", "--detach", str(tree), tip)
    cut = runner(["git", "-C", str(checkout), *add], disposable_tree.CUT_TIMEOUT)
    if not e2e_results.ok(cut):
        return 1, f"could not cut a tree at {tip[:12]}: {e2e_results.said(cut)}"
    try:
        env = {**os.environ, **RUN_ENV}
        argv = [sweep.console_python(), str(tree / CONTRACT)]
        done = runner(argv, timeout, cwd=str(tree), env=env, creationflags=NORMAL_PRIORITY)
        output = f"{getattr(done, 'stdout', '') or ''}\n{getattr(done, 'stderr', '') or ''}"
        output += kept_details(output, tree)
    finally:
        left = disposable_tree.destroy(checkout, tree, runner)
    if left:
        output += f"\n{left}"
    return int(getattr(done, "returncode", 1)), output


def deploy_project(
    name: str,
    checkout: Path,
    *,
    root: Path = REPO_ROOT,
    git_for: Callable[[Path], Git] = sweep.git_for,
    runner: Runner = sweep.run_bounded,
    now: Callable[[], _dt.datetime] = _dt.datetime.now,
) -> Deployed | None:
    """Deploy origin's tip of `name` when it is owed one; None when nothing ran, or the
    contract put it off (`LATER`), which leaves it owed."""
    tip = deployable_tip(git_for(checkout))
    if not tip or not is_due(read(name, root), tip, now()):
        return None
    with deploy_lock(name, checkout, LOCK_WAIT) as free:
        last = read(name, root)  # again: a recheck may have just deployed it
        if not free or not is_due(last, tip, now()):
            return None
        code, output = run_contract(checkout, tip, runner)
        if code == LATER:
            print(f"{name}: deploy of {tip[:12]} put off: {output.strip()}", flush=True)
            return None
        result = judged(name, tip, code, last, now())
        write(result, output, root)
    return result


def deployable_tip(git: Git) -> str:
    """Origin's tip, freshly fetched, when it carries `CONTRACT`; "" otherwise."""
    if not e2e_results.ok(git("fetch", "--quiet", "origin")):
        return ""
    base = tb.detect_default_branch(git, fallback="main")
    tip = e2e_results.origin_tip(git, base)
    held = tip and e2e_results.ok(git("cat-file", "-e", f"origin/{base}:{CONTRACT}"))
    return tip if held else ""


def judged(name: str, tip: str, code: int, last: Deployed | None, at: _dt.datetime) -> Deployed:
    """The record of a contract that ended with `code`, `last` being the one before it."""
    stamp = at.isoformat(timespec="seconds")
    if code == 0:
        return Deployed(name, tip, PASSED, stamp)
    why = "timed out" if code == sweep.TIMED_OUT else f"exit {code}"
    return Deployed(name, tip, FAILED, stamp, why, passed_before(last))


@contextlib.contextmanager
def deploy_lock(name: str, checkout: Path, wait: float) -> Iterator[bool]:
    """Whether this process may deploy `name` now: False while another one is. The
    scheduled job and the fix pass's `recheck` both cut and clear this module's trees,
    so one would delete the other's under it. A lock that cannot be made at all is no
    evidence of another deploy (`worktree._dir_lock`)."""
    lock = f"{PREFIX}{name}.lock"
    with worktree.named_lock(checkout.parent, lock, wait, LOCK_STALE) as held:
        yield held or not (worktree.boxes_root(checkout.parent) / lock).is_dir()


def is_old_red(last: Deployed, now: _dt.datetime) -> bool:
    """Whether `last` is a red read long enough ago that someone may have fixed it since."""
    if last.status != FAILED:
        return False
    try:
        return now - _dt.datetime.fromisoformat(last.finished) >= RECHECK_AFTER
    except (ValueError, TypeError):
        return True


def recheck(
    name: str,
    checkout: Path,
    *,
    root: Path,
    git_for: Callable[[Path], Git] = sweep.git_for,
    runner: Runner = sweep.run_bounded,
    now: Callable[[], _dt.datetime] = _dt.datetime.now,
) -> Deployed | None:
    """What `name`'s deploy says now, asked right before a fixer is sent at a red one:
    an old red is deployed again, without waiting for `RETRY`. None when there is no
    record; status `DEPLOYING` while another process deploys it or its contract puts it
    off (`LATER`).

    pathswitch's red of 23:00 was installed at 23:05 by a health fixer over SSH, and the
    pass sent a deploy fixer at 23:21, whose first run answered "already installed;
    nothing to do" (cf4a7a8f). A run ended at `RECHECK_TIMEOUT` says nothing about the
    deploy, whose own limit is longer, but it may have installed before it was ended:
    tvshell's installs in seconds and then tests for four minutes, so no recheck could
    ever clear its red (e4067cbf). So the contract is asked once more, for
    `RECHECK_AGAIN`: one with nothing left to do says so at once. The red on record
    stands when that is cut short too."""
    last = read(name, root)
    if last is None or not is_old_red(last, now()):
        return last
    tip = deployable_tip(git_for(checkout))
    if not tip:
        return last
    with deploy_lock(name, checkout, 0) as free:
        if not free:
            return replace(last, status=DEPLOYING)
        last = read(name, root) or last
        if not is_old_red(last, now()):
            return last
        code, output = run_contract(checkout, tip, runner, RECHECK_TIMEOUT)
        if code == sweep.TIMED_OUT:
            code, output = run_contract(checkout, tip, runner, RECHECK_AGAIN)
        if code == sweep.TIMED_OUT:
            return last
        if code == LATER:
            return replace(last, status=DEPLOYING)
        result = judged(name, tip, code, last, now())
        write(result, output, root)
    return result


def line_for(result: Deployed) -> str:
    said = f" ({result.reason})" if result.reason else ""
    where = (RESULTS_DIR / result.project).as_posix()
    return f"{result.project}: deploy {result.status} at {result.sha[:12]}{said}; see {where}"


class Seams(Protocol):
    """What `deploy_all` reads off `e2e-pass.Seams`, a frozen dataclass: read-only."""

    @property
    def root(self) -> Path: ...
    @property
    def git_for(self) -> Callable[[Path], Git]: ...
    @property
    def runner(self) -> Runner: ...
    @property
    def now(self) -> Callable[[], _dt.datetime]: ...


def signature_of(result: Deployed) -> tuple[str, ...]:
    """The one line a red deploy is grouped and deduped by: the project and the kind of
    failure, never the commit or anything the script printed, which change per run."""
    return (f"{result.project}: {CONTRACT} failed ({result.reason or 'exit non-zero'})",)


def to_failure(
    result: Deployed, base: str, tip: str, root: Path = REPO_ROOT
) -> fix_plan.Failure | None:
    """A red deploy as the fix pass's `Failure`; None for anything else. `tip` is
    origin/`base` now, so a red at a commit since moved past is held for the next deploy
    (`fix_plan.is_stale_local`), which this job runs within the half hour.

    It carries the last clean deploy as `green_at`, so only fixers sent since then count
    against it (`fix_budget.since_for`). The signature names no commit, so without that
    every red deploy of a project is one problem for life: pathswitch's needs an
    administrator at each merge, and its third was filed fixers-exhausted with no fixer
    sent, though the two before it had each been installed (13c0436d)."""
    if result.status != FAILED:
        return None
    evidence = result_path(result.project, root).parent
    return fix_plan.Failure(
        kind=fix_plan.LOCAL,
        project=result.project,
        number=0,
        title=f"Deploy red on {base}",
        url="",
        base=base,
        sha=result.sha,
        workflow=fix_plan.DEPLOY,
        signature=signature_of(result),
        evidence=str(evidence) if evidence.is_dir() else "",
        tip=tip,
        green_at=green_at(result),
    )


def collect(
    projects_root: Path,
    projects: Iterable[str],
    git_for: Callable[[Path], Git],
    root: Path | None = None,
) -> list[fix_plan.Failure]:
    """Every project's red deploy on this machine, read against origin's tip now."""
    devkit = root or projects_root / "devkit"
    found: list[fix_plan.Failure] = []
    for project in projects:
        result = read(project, devkit)
        checkout = projects_root / project
        if result is None or result.status != FAILED or not checkout.is_dir():
            continue
        git = git_for(checkout)
        base = tb.detect_default_branch(git, fallback="main")
        failure = to_failure(result, base, e2e_results.origin_tip(git, base), devkit)
        if failure is not None:
            found.append(failure)
    return found


def deploy_all(root: Path, names: Iterable[str], seams: Seams) -> list[Deployed]:
    """Every project in `names` owed a deploy, deployed; what ran, each line printed."""
    ran: list[Deployed] = []
    for name in names:
        checkout = root / name
        if not checkout.is_dir():
            continue
        result = deploy_project(
            name,
            checkout,
            root=seams.root,
            git_for=seams.git_for,
            runner=seams.runner,
            now=seams.now,
        )
        if result is not None:
            print(line_for(result), flush=True)
            ran.append(result)
    return ran
