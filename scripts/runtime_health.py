#!/usr/bin/env python3
"""Read what each project's installed programs crashed on, and send its fixer at it.

**The gap this closes.** The fix pass sends a fixer at what a test says is red, and a
program that crashes in use breaks no test: tvshell's helper and Kodi failed night after
night on the TV with every gate green. tvshell had wired its own answer -- a health check
read as one of its local end-to-end tests -- which ran only when that tier did, and the
tier skips a checkout off its default branch: it went unrun for eleven days.

So the check is a contract of its own, run here on every fire of `devkit-local-e2e`,
right after `deploy_merged.py` installs what merged, and before that job's idle wait:

- **The project owns `scripts/health.py`** (`e2e_results.HEALTH_CONTRACT`). Exit 0
  healthy, anything else unhealthy, each problem printed as a pytest `FAILED <id>` line
  whose id is stable across recurrences: the kind and where, never a time or a count,
  so a crash seen forty times is one fixer. Evidence goes to `logs/runtime-health.json`
  in the tree, which this copies beside the result before the tree goes. A program the
  project does not run on this machine is healthy here. A Python program can record its
  own errors with the vendored `scripts/hooks/runtime_errors.py` and hand the whole
  contract to it.
- **Optional.** A project with no script on origin's tip has no result at all: a
  library has nothing running to watch, and a missing check is not a red.
- **Only what happened since the installed code was installed counts.** The deploy's
  green finish is handed over as `DEVKIT_HEALTH_SINCE` (`SINCE_ENV`), absent when this
  machine has deployed nothing; the script cuts its window there, or wherever it knows
  better (tvshell cuts at its helper's build time). So a fixer's merged fix, once
  deployed, makes the crash it fixed history rather than a red that sends another.
- **Run as `scripts/deploy.py` is**: in a detached tree at origin's tip, under the
  machine's console Python with `DEVKIT_HEALTH=1`, cwd the tree, so a person's branch
  or dirty checkout neither blocks it nor is read by it. The script is stdlib-only or
  hands itself to the project's toolchain, and is quick: it reads logs, it runs nothing.
- **A red is a `fix_plan.LOCAL` of workflow `RUNTIME_HEALTH`**, through
  `e2e_results.HEALTH`: the same result file, the same per-commit ledger and
  `ATTEMPTS`, the same trigger signal as the two test tiers. Each id is prefixed with
  the project (`signed`), since `fix_cycle.shared_signatures` reads one id in two
  projects as one devkit cause, and two programs both called `helper-down` are not.
- **A project's acceptance checks run here too** (`acceptance.py`): each `checks/<id>.toml`
  goes to a checker that never saw its fix, and once passed is measured again on every
  run, red as `health::check::<project>::<id>`, an id that names its project already.

Tested in `tests/test_runtime_health.py`.
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import os
import sys
from collections.abc import Callable, Iterable
from dataclasses import replace
from pathlib import Path
from typing import Protocol

sys.path.insert(0, str(Path(__file__).resolve().parent))
import acceptance
import deploy_merged
import disposable_tree
import e2e_results
import fix_plan
import sweep
import task_branch as tb

REPO_ROOT = Path(__file__).resolve().parents[1]

TIER = e2e_results.HEALTH
CONTRACT = e2e_results.HEALTH_CONTRACT
ENV_FLAG = "DEVKIT_HEALTH"
# When the code installed now was installed: the window a check reads from.
SINCE_ENV = "DEVKIT_HEALTH_SINCE"
RUN_ENV = {ENV_FLAG: "1", "PYTHONUTF8": "1"}
# The tree this module cuts, apart from the deploy's and the medium tier's.
PREFIX = "health-"
# A check reads logs; one that runs for minutes is doing something else.
TIMEOUT = 5 * 60.0
# The project's evidence, in its tree, and the name it keeps beside the result.
ARTIFACT = Path("logs") / "runtime-health.json"
EVIDENCE_FILE = "runtime-health.json"

Git = sweep.Git
Runner = Callable[..., object]


def since(name: str, root: Path = REPO_ROOT) -> str:
    """When this machine last installed `name` cleanly; "" when it never has."""
    deployed = deploy_merged.read(name, root)
    if deployed is None or deployed.status != deploy_merged.PASSED:
        return ""
    return deployed.finished


def deployed_after(name: str, started: str, root: Path = REPO_ROOT) -> str:
    """The commit this machine deployed cleanly after `started`; "" when none was, or
    either time cannot be read. A red read before that install is not about the code
    installed now: its window was cut by the deploy (`SINCE_ENV`)."""
    deployed = deploy_merged.read(name, root)
    if deployed is None or deployed.status != deploy_merged.PASSED or not started:
        return ""
    try:
        installed = _dt.datetime.fromisoformat(deployed.finished)
        later = installed > _dt.datetime.fromisoformat(started)
    except (TypeError, ValueError):
        return ""
    return deployed.sha if later else ""


def redeployed(
    failures: Iterable[fix_plan.Failure], root: Path = REPO_ROOT
) -> list[fix_plan.Failure]:
    """`failures`, each runtime health red marked with the deploy that came after it
    (`fix_plan.Failure.redeployed`), which the plan holds for the next health run.

    tvshell's #92 fixed two crash ids and was deployed, and the pass still sent a second
    fixer at the red read before that install; it found the check reading zero (2e7700f0).
    """
    marked = []
    for failure in failures:
        if failure.kind == fix_plan.LOCAL and failure.workflow == fix_plan.RUNTIME_HEALTH:
            result = e2e_results.read(failure.project, root, TIER)
            started = result.started if result is not None else ""
            if since_red := deployed_after(failure.project, started, root):
                failure = replace(failure, redeployed=since_red)
        marked.append(failure)
    return marked


def undeployed(
    failures: Iterable[fix_plan.Failure], root: Path = REPO_ROOT
) -> list[fix_plan.Failure]:
    """`failures`, each runtime health red of a project whose last deploy here failed
    marked with that commit (`fix_plan.Failure.deploy_failed`), which the plan holds for
    the deploy: the check read an install older than what merged (ea818e7b)."""
    marked = []
    for failure in failures:
        if failure.kind == fix_plan.LOCAL and failure.workflow == fix_plan.RUNTIME_HEALTH:
            deployed = deploy_merged.read(failure.project, root)
            if deployed is not None and deployed.status == deploy_merged.FAILED:
                failure = replace(failure, deploy_failed=deployed.sha)
        marked.append(failure)
    return marked


def check_edited(failure: fix_plan.Failure, git: e2e_results.Git) -> str:
    """The tip, when every finding of a health red is an acceptance check whose
    `checks/<id>.toml` changed between the red run and that tip; else "".

    tvshell's #131 rewrote `dell-wake`'s check as its checker's mismeasure verdict asked,
    and the pass still sent a fixer at the red read at the commit before it (d11af38f):
    no deploy came between, so `redeployed` had nothing to hold it on. An edited check is
    judged afresh by the next health run, so the old verdict is about a check that is
    gone. A crash among the findings, or a diff git cannot read, is sent as it is.
    """
    if failure.workflow != fix_plan.RUNTIME_HEALTH or failure.tip in ("", failure.sha):
        return ""
    own = acceptance.finding_id(failure.project, "")
    if not failure.sha or not failure.signature:
        return ""
    for finding in failure.signature:
        ident = finding.removeprefix(own)
        if ident == finding or not ident:
            return ""
        path = f"{acceptance.CHECKS_DIR}/{ident}.toml"
        done = git("diff", "--quiet", failure.sha, failure.tip, "--", path)
        if getattr(done, "returncode", 0) != 1:
            return ""
    return failure.tip


def rechecked(
    failures: Iterable[fix_plan.Failure],
    projects_root: Path,
    git_for: Callable[[Path], e2e_results.Git],
) -> list[fix_plan.Failure]:
    """`failures`, each runtime health red whose every check was edited since its run
    marked with the tip that edited them (`fix_plan.Failure.check_edited`), which the
    plan holds for the next health run (`check_edited`)."""
    marked = []
    for failure in failures:
        if failure.kind == fix_plan.LOCAL and failure.workflow == fix_plan.RUNTIME_HEALTH:
            checkout = projects_root / failure.project
            if checkout.is_dir() and (tip := check_edited(failure, git_for(checkout))):
                failure = replace(failure, check_edited=tip)
        marked.append(failure)
    return marked


def signed(signature: Iterable[str], project: str) -> tuple[str, ...]:
    """Each id named for its project, once: `<project>::<id>`. The line a run that named
    nothing is signed by (`e2e_results.signature_of`) names it already, and so does an
    acceptance check's (`acceptance.finding_id`)."""
    own = (f"{project}:", acceptance.finding_id(project, ""))
    return tuple(entry if entry.startswith(own) else f"{project}::{entry}" for entry in signature)


def path_for(checkout: Path, sha: str) -> Path:
    return disposable_tree.aw.default_root(checkout) / f"{PREFIX}{sha[:12]}"


def clear_leftovers(checkout: Path, runner: Runner) -> None:
    """Remove what a killed run of this module left. Only this module cuts the prefix,
    and the scheduler never runs two of its job at once (`IgnoreNew`)."""
    root = disposable_tree.aw.default_root(checkout)
    for tree in sorted(root.glob(f"{PREFIX}*")) if root.is_dir() else []:
        disposable_tree.destroy(checkout, tree, runner)


def run_contract(
    checkout: Path, tip: str, runner: Runner, window: str = ""
) -> tuple[int, str, str]:
    """`(exit code, output, evidence)` of `CONTRACT` in a tree at `tip`, the tree gone
    afterwards. `evidence` is the artifact the script wrote, "" when it wrote none."""
    clear_leftovers(checkout, runner)
    tree = path_for(checkout, tip)
    tree.parent.mkdir(parents=True, exist_ok=True)
    add = ("worktree", "add", "--quiet", "--force", "--force", "--detach", str(tree), tip)
    cut = runner(["git", "-C", str(checkout), *add], disposable_tree.CUT_TIMEOUT)
    if not e2e_results.ok(cut):
        return 1, f"could not cut a tree at {tip[:12]}: {e2e_results.said(cut)}", ""
    evidence = ""
    try:
        env = {**os.environ, **RUN_ENV}
        env.pop(SINCE_ENV, None)
        if window:
            env[SINCE_ENV] = window
        # An ignored `logs/` survives a tree that could not be removed, and `add --force`
        # reuses its path: an artifact left there is an earlier run's, not this one's.
        with contextlib.suppress(OSError):
            (tree / ARTIFACT).unlink(missing_ok=True)
        argv = [sweep.console_python(), str(tree / CONTRACT)]
        done = runner(argv, TIMEOUT, cwd=str(tree), env=env)
        try:
            evidence = (tree / ARTIFACT).read_text(encoding="utf-8", errors="replace")
        except OSError:
            evidence = ""
    finally:
        left = disposable_tree.destroy(checkout, tree, runner)
    output = f"{getattr(done, 'stdout', '') or ''}\n{getattr(done, 'stderr', '') or ''}"
    if left:
        output += f"\n{left}"
    return int(getattr(done, "returncode", 1)), output, evidence


def keep_evidence(name: str, evidence: str, root: Path) -> None:
    """The run's artifact beside its result, or none: an old one would mislead a fixer."""
    path = e2e_results.result_dir(name, root, TIER) / EVIDENCE_FILE
    if evidence:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(evidence, encoding="utf-8")
    else:
        path.unlink(missing_ok=True)


def _dropped(
    name: str, tip: str, base: str, previous: e2e_results.Result | None, started: str, root: Path
) -> e2e_results.Result | None:
    """A project that dropped its check after a red is recorded as skipped, so the red it
    left is not read as standing for ever; one that never had a red has no result."""
    if previous is None or previous.status == e2e_results.SKIPPED:
        return None
    gone = e2e_results.Result(
        name,
        e2e_results.SKIPPED,
        sha=tip,
        base=base,
        started=started,
        finished=started,
        reason=f"origin/{base} has no {CONTRACT}",
    )
    e2e_results.write(gone, root, TIER)
    keep_evidence(name, "", root)
    return gone


def _has_contract(git: Git, base: str, owned: bool) -> bool:
    """Whether this PC runs `CONTRACT` at origin's `base`: only where the project is owned."""
    return owned and e2e_results.ok(git("cat-file", "-e", f"origin/{base}:{CONTRACT}"))


def check_project(
    name: str,
    checkout: Path,
    *,
    git_for: Callable[[Path], Git] = sweep.git_for,
    seams: acceptance.Seams | None = None,
    owned: bool = True,
) -> e2e_results.Result | None:
    """`name`'s health at origin's tip; None when it has no check or origin is unread.

    Its acceptance checks (`acceptance.py`) are part of its health: each fix's check,
    once passed, is measured again here, and a project with checks and no `CONTRACT` is
    judged on its checks alone. `seams` carries the root, runner and clock both halves
    use, so the health script and the checks can never be run against different ones.

    A project `devkit.localE2e` assigns another PC is not `owned` here: its `CONTRACT`
    is that PC's, and only the checks whose `on` names this PC are judged, since its
    owner passes them over. devkit's `session-test-runs` reads this PC's transcripts and
    its owner was the laptop, so it was measured nowhere (2026-12-19).
    """
    seams = seams or acceptance.Seams()
    root, runner, now = seams.root, seams.runner, seams.now
    git = git_for(checkout)
    if not e2e_results.ok(git("fetch", "--quiet", "origin")):
        return None
    base = tb.detect_default_branch(git, fallback="main")
    tip = e2e_results.origin_tip(git, base)
    if not tip:
        return None
    previous = e2e_results.read(name, root, TIER)
    started = now().isoformat(timespec="seconds")
    found = acceptance.checks_here(git, f"origin/{base}", seams.host, pinned_only=not owned)
    has_checks, checked = acceptance.tend_checks(name, checkout, found, tip, seams)
    has_contract = _has_contract(git, base, owned)
    if not has_contract and not has_checks:
        return _dropped(name, tip, base, previous, started, root) if owned else None
    code, output, evidence = (
        run_contract(checkout, tip, runner, since(name, root)) if has_contract else (0, "", "")
    )
    if any(line.startswith("FAILED ") for line in checked):
        code = code or 1
    accepted = "\n".join(checked)
    output = f"{output}\n{accepted}".strip("\n") if accepted else output
    ended = e2e_results.Result(
        name,
        e2e_results.SKIPPED,
        sha=tip,
        base=base,
        started=started,
        finished=now().isoformat(timespec="seconds"),
    )
    reason = "timed out" if code == sweep.TIMED_OUT else ""
    result = e2e_results.verdict(ended, code, output, TIER, reason)
    if result.status == e2e_results.FAILED:
        result = replace(result, signature=signed(result.signature, name))
    result = e2e_results.carried(result, previous)
    e2e_results.record(result, output, root, TIER)
    keep_evidence(name, evidence, root)
    return result


class Seams(Protocol):
    """What `check_all` reads off `e2e-pass.Seams`, a frozen dataclass: read-only."""

    @property
    def root(self) -> Path: ...
    @property
    def git_for(self) -> Callable[[Path], Git]: ...
    @property
    def runner(self) -> Runner: ...
    @property
    def now(self) -> Callable[[], _dt.datetime]: ...


def check_all(
    root: Path, names: Iterable[str], seams: Seams, others: Iterable[str] = ()
) -> list[e2e_results.Result]:
    """Every project in `names` with a check, checked, and each of `others` (assigned
    another PC) for the checks pinned to this one; what ran, each line printed."""
    names = list(names)
    every = [(name, True) for name in names]
    every += [(name, False) for name in others if name not in names]
    ran: list[e2e_results.Result] = []
    for name, owned in every:
        checkout = root / name
        if not checkout.is_dir():
            continue
        result = check_project(
            name,
            checkout,
            git_for=seams.git_for,
            seams=acceptance.Seams(root=seams.root, runner=seams.runner, now=seams.now),
            owned=owned,
        )
        if result is not None:
            print(f"health {e2e_results.line_for(result)}", flush=True)
            ran.append(result)
    return ran
