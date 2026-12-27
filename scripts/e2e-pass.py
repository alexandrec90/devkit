#!/usr/bin/env python3
"""Run every registered project's local end-to-end tests, once you are away from the PC.

The tests no hosted runner can run -- the checkouts beside this one, a Docker stack, a
browser, a credential -- run here, on the workstation that has all of them, and
what they find reaches the fix pass as a red default branch (`e2e_results.py` owns that
half and says why it is a result file rather than this job's exit code).

    e2e-pass.py run --due             # what `devkit-local-e2e` runs every half hour,
                                      # after deploying what merged (`deploy_merged.py`)
    e2e-pass.py run [PROJECT ...]     # by hand: these, once the PC is idle
    e2e-pass.py run --no-wait devkit  # now, by hand, whoever is at the keyboard
    e2e-pass.py status                # each project's last result

**Only while the PC is idle, behind everything else on it.** The scheduled fire
(`install-e2e-schedule.py`) runs each project whose tip moved since its last verdict
(`is_due`), and only while the keyboard and mouse have been still for `--idle-minutes`,
or far longer for a tier that opens windows (`OPENS_WINDOWS`): a window under someone's
cursor is worse than a run an hour late. A PC in use is the next fire's. Once a night was
too slow for a tip that moves a hundred times a day: the fix pass holds a red whose commit
the tip has passed, so a night's red was moot by the time it was read. Everything runs at
below-normal priority (`low_priority.py`). By hand without `--due`, the pass waits for
that stillness itself and gives up at `--until`. The wait is ours rather than the scheduler's `RunOnlyIfIdle`: the scheduler's idle wait
is a setting no test can drive and that newer Windows versions document as ignored,
while `GetLastInputInfo` is one stdlib call a test can replace.

**What is tested is origin's tip, from the static checkout.** A box would be cut fresh
and could not answer the checks whose whole subject is the static checkout (the
checkouts beside it, which `support.live_checkouts` reads). So each checkout must be on its default branch with
no tracked edit, and is fast-forwarded to `origin/<default>` -- `merge --ff-only`, the
same move `sweep.py --sync` makes, which never rewrites anything. A checkout that is not
in that state is skipped with the reason written to its result: a person is working in
it, and it is theirs. **A skip that lasts a day is a failure of the job** (`SKIP_CEILING`):
a checkout left off its default branch is no longer a person working, it is a tier that
has stopped running, and only the job's exit code reaches the events ledger.

**The runtime health check runs on every fire too** (`runtime_health.py`), right after
the deploy and before the idle wait: it reads what the installed programs logged, in a
tree at origin's tip, so neither a PC in use nor a checkout off its branch stops it.
Robo QA follows it (`robo_qa.py`): a project whose merged PRs have passed every tier gets
a session that validates their real behaviour on this PC.

**Every project owes `scripts/e2e.py`** (`e2e_results.CONTRACT`). One whose
`origin/<default>` has none is recorded red as a missing tier (`record_missing`), which
sends its fixer to write one. It is asked of origin, not of the checkout: a checkout a
person is working in may lag, and the tier a fixer just merged must stop the red the
next night, whatever branch the static checkout is on. No idle wait comes first, since
nothing runs.

**A tier that needs nothing of this PC runs in CI, not here.** A project whose
`.devkit.toml` says `e2e = "ci"` under `[delivery]` runs `scripts/e2e.py` in its `PR Gate`
on the default branch, so its checkout is still brought to the tip and the run is
recorded as a skip naming that (`runs_in_ci`), never run and never red here. The script is
still owed: CI runs it.

**One machine tests each project** (`SETTING`'s `hosts`). `projects.toml` is the same
on every PC and every PC registers the job, so with several of them each would test
every project, write its own result and send its own fixer at the same red. `hosts`
names the machine, in `devkit.remoteControl`'s shape (`rc_config.parse_hosts`): one
name for every project, or `{"*": "pc-a", "carameli": "pc-b"}` to spread them. Moving
the job is editing that value; each PC reads it at fire time, so nothing is re-registered.
Absent, every machine tests its own checkouts, which is right while there is one.
A host silent for `job_claims.OWNER_SILENT_AFTER` has its test runs taken over, never its
deploy, health check or robo QA (`own_here`): those install on, read or use the PC they
run on.

**With no `hosts` and a role, the machines claim each run instead** (`machine_role.py`):
`e2e-<project>-<sha12>` through `job_claims`, which a `worker` takes as soon as it is
idle and a `workstation` only once `job_claims.WORKER_FIRST` has passed with nobody
claiming it -- or at once when no worker's heartbeat is fresh (`job_claims.live_workers`),
so a worker that is off leaves the tier running on time. A run that happened
marks its claim finished (`finished`), so the other PC never re-tests the commit at the
TTL. Either way, no run starts below the disk floor (`job_claims.disk_refusal`).

**A PC that cannot give a run is never the project's red** (`machine_unready`). Each run
starts on a PATH rebuilt from the registry, since the job's own can be missing what has
been installed or put back since it started. A checkout with a compose file runs only
once Docker's engine answers. A silent engine is a skip that names it, so after
`SKIP_CEILING` -- `REBOOT_CEILING` when a reboot Windows owes is why -- it is a failure of this job and goes to the ledger as the machine's
problem, not as a red for that project's fixer.

Exits 0 whenever every project reached a verdict, red included; non-zero only when the
pass itself broke, or a checkout has refused the tier for a day, which `log-wrap.py`
files on the ledger as a harness defect.

Tested in `tests/test_e2e_pass.py`.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import datetime as _dt
import json
import os
import re
import sys
import time
import tomllib
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import change_audit
import collector_tasks
import deploy_merged
import desktop_lease
import devkit_project
import disposable_tree
import e2e_results
import git_trust
import job_claims
import low_priority
import machine_path
import machine_role
import rc_config
import robo_qa
import runtime_health
import sweep
import task_branch as tb
import worktree_env

sys.path.insert(0, str(Path(__file__).resolve().parent / "hooks"))
import venv_pin

REPO_ROOT = Path(__file__).resolve().parents[1]

# Set in the environment of every `scripts/e2e.py` the pass runs, so a project's script
# can tell the scheduled run from a person's (and, say, refuse to skip what it would
# skip by hand).
ENV_FLAG = "DEVKIT_E2E"

# What every run adds to the environment it inherits. A name, not an inline literal,
# because a fixer's prompt has to tell it what to set to reproduce a red run
# (`fix_prompts.LOCAL_ENV`, which a test holds to this).
RUN_ENV = {ENV_FLAG: "1", "PYTHONUTF8": "1"}

# What a project's `.devkit.toml` says, under `[delivery]`, when no test in its tier needs
# this PC: its `PR Gate` runs `scripts/e2e.py` on the default branch instead
# (`runs_in_ci`). Read off the file rather than `harness_config`, as `medium_tier` is.
DEVKIT_TOML = ".devkit.toml"
CI_TIER = ("e2e", "ci")
IN_CI = "runs in CI: [delivery] e2e = 'ci', so the PR Gate's E2E job is this tier"

# The shared setting that assigns each project's nightly run to one machine.
SETTING = rc_config.LOCAL_E2E_SETTING

DEFAULT_IDLE_MINUTES = 10
DEFAULT_UNTIL = "06:30"
# One project's ceiling. A hung browser or stack is the likely way to reach it, and the
# run is ended with its whole process tree and recorded red, naming the timeout.
DEFAULT_TIMEOUT_MINUTES = 60
# How often the idle wait looks again.
POLL_SECONDS = 120
# Who the scheduled runs hold the desktop as (`desktop_lease.py`).
DESKTOP = "e2e-pass"

Clock = Callable[[], _dt.datetime]
Idle = Callable[[], float]
Sleep = Callable[[float], None]
Git = sweep.Git


# --- idle ---------------------------------------------------------------------------------


def idle_seconds() -> float:
    """Seconds since the last keyboard or mouse input in this session.

    `GetLastInputInfo` answers for the interactive session the task runs in -- every
    devkit job runs with the interactive token (`devkit_schtasks.task_xml`). Elsewhere
    there is no session to disturb, so the answer is "idle forever".
    """
    if sys.platform != "win32":
        return float("inf")

    class LastInput(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

    info = LastInput()
    info.cbSize = ctypes.sizeof(LastInput)
    windll = ctypes.windll  # win32 only: mypy narrows on the platform guard above
    if not windll.user32.GetLastInputInfo(ctypes.byref(info)):
        return 0.0
    # Both are 32-bit millisecond tick counts, so the difference wraps every 49.7 days.
    elapsed = (windll.kernel32.GetTickCount() - info.dwTime) & 0xFFFFFFFF
    return elapsed / 1000.0


def deadline_at(until: str, now: _dt.datetime) -> _dt.datetime:
    """The next `until` (HH:MM, local) after `now`: tonight's 06:30 for a 01:00 start,
    and tomorrow's for a run started by hand at 07:00."""
    hour, minute = (int(part) for part in until.split(":", 1))
    at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return at if at > now else at + _dt.timedelta(days=1)


def wait_for_idle(
    need: float,
    deadline: _dt.datetime,
    *,
    idle: Idle = idle_seconds,
    now: Clock = _dt.datetime.now,
    sleep: Sleep = time.sleep,
    poll: float = POLL_SECONDS,
) -> bool:
    """Block until input has been still for `need` seconds; False once `deadline` passes.

    Sleeps no longer than the stillness still owed, so a machine that went quiet a minute
    before a poll is not made to wait a whole extra poll.
    """
    while True:
        still = idle()
        if still >= need:
            return True
        left = (deadline - now()).total_seconds()
        if left <= 0:
            return False
        sleep(max(1.0, min(poll, need - still, left)))


# --- one project --------------------------------------------------------------------------


def prepare(git: Git, base: str) -> tuple[str, str]:
    """`(sha, "")` with the checkout at origin/<base>'s tip, or `("", why)` when it is not
    this pass's to move."""
    ok, out, said = e2e_results.ok, e2e_results.out, e2e_results.said
    fetched = git("fetch", "--quiet", "origin")
    if not ok(fetched):
        return "", f"git fetch failed: {said(fetched)}"
    branch = out(git("branch", "--show-current"))
    if branch != base:
        return "", f"checkout is on {branch or 'a detached HEAD'}, not {base}"
    dirty = git("status", "--porcelain", "--untracked-files=no")
    if not ok(dirty) or out(dirty):
        return "", "checkout has uncommitted changes to tracked files"
    merged = git("merge", "--ff-only", "--quiet", f"origin/{base}")
    if not ok(merged):
        return "", f"cannot fast-forward to origin/{base}: {said(merged)}"
    return out(git("rev-parse", "HEAD")), ""


def runs_in_ci(project_dir: Path) -> bool:
    """Whether the checkout's `.devkit.toml` hands its whole tier to CI (`CI_TIER`).

    A project whose end-to-end tests need nothing of this PC runs `scripts/e2e.py` in its
    `PR Gate` on the default branch, where a red reaches the fix pass the way any gate red
    does. Running it here as well would spend the PC on a second verdict for the same
    commit, and the red would be filed twice. Unreadable or absent is "no": the PC runs it.
    """
    try:
        manifest = tomllib.loads((project_dir / DEVKIT_TOML).read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return False
    delivery = manifest.get("delivery")
    return isinstance(delivery, dict) and delivery.get(CI_TIER[0]) == CI_TIER[1]


def unprovisioned(project_dir: Path, runner=sweep.run_bounded) -> str:
    """ "" once a Python checkout has its `.venv`, provisioning one where it has none; else
    why it could not be. One with no `pyproject.toml` runs on the machine's Python, by the
    tier's contract.

    696d77ac: productivity-tracker's checkout on this PC had never been provisioned, so
    its tier ran under the machine's Python, which has pytest but not the project's
    Pillow, and `test_the_icon_draws_a_row_per_colour` was red on `No module named 'PIL'`
    -- and two fixers left it red, since nothing in the project was wrong.

    A `.venv` the project's Python pin has moved past is rebuilt (`venv_pin.rebuild`)."""
    if not (project_dir / "pyproject.toml").is_file():
        return ""

    def provision() -> str:
        return disposable_tree.provision(project_dir, runner)

    if e2e_results.venv_interpreter(project_dir, ""):
        return venv_pin.rebuild(project_dir, provision)
    return provision()


def fresh_path(windows: bool = os.name == "nt") -> None:
    """This process's PATH with what the registry holds now, and Docker's CLI, put back
    (`machine_path.with_registry`, `collector_tasks.with_docker_bin`), for the provisioning
    and the run that inherit it; never off Windows. The job's PATH is the one it started
    with, and photolab's 2026-12-18 run found neither `npm` nor `docker` on it (291ad399)."""
    if windows:
        merged = machine_path.with_registry(os.environ.get("PATH", ""))
        os.environ["PATH"] = collector_tasks.with_docker_bin(merged)


# The skip's reason when a project's stack needs Docker and the engine is silent: the
# machine's problem, so never the project's red (ee139ae2).
ENGINE_SILENT = "Docker's engine does not answer, and no change to the project can fix that"


def engine_silence(project_dir: Path, run=collector_tasks.spawn) -> str:
    """ "" when the checkout has no compose file or Docker's engine answers, waited for as a
    collector fire waits (`collector_tasks.await_engine`); else why the run cannot be one."""
    if not any((project_dir / name).is_file() for name in worktree_env.COMPOSE_FILES):
        return ""
    code, out = collector_tasks.probe(project_dir, run)
    if code != 0:
        code, out = collector_tasks.await_engine(project_dir, run)
    if code == 0:
        return ""
    why = f"{ENGINE_SILENT}: {collector_tasks.first(out)}"
    # 0e3de90b: a reboot Windows owes kept WSL2, and so the engine, down for a night.
    return f"{why} -- {collector_tasks.REBOOT_STEP}" if collector_tasks.reboot_pending() else why


# The skip's reason when a provisioning step's program could not even start
# (`worktree.run_steps`' "could not run"): a tool this PC lacks, which no change to the
# project can supply, so never the project's red (2e470ddb). A step that ran and failed
# is still the project's, and its own red says why.
TOOL_MISSING = "a tool the checkout's provisioning runs is missing on this PC"
_COULD_NOT_RUN = re.compile(r"FAILED provision: (.+?) could not run \((.*)\)")


def missing_tool(unready: str) -> str:
    """`TOOL_MISSING` and the step, when `unready` says a step could not start; else ""."""
    found = _COULD_NOT_RUN.search(unready)
    return f"{TOOL_MISSING}: `{found[1]}` ({found[2]})" if found else ""


def machines_fault(unready: str) -> str:
    """The skip's reason when `unready` is this PC's state rather than the project's: a
    missing tool, or a `.venv` a running program keeps on the old Python; else ""."""
    return unready if unready.startswith(venv_pin.IN_USE) else missing_tool(unready)


def machine_unready(project_dir: Path) -> str:
    """Why this PC cannot give `project_dir` a run that judges the project, or ""."""
    fresh_path()
    return engine_silence(project_dir)


def run_contract(project_dir: Path, timeout: float, runner=sweep.run_bounded) -> object:
    """`scripts/e2e.py` run in `project_dir` under the project's own interpreter."""
    python = e2e_results.venv_interpreter(project_dir, sweep.console_python())
    env = {**os.environ, **RUN_ENV}
    argv = [python, str(project_dir / e2e_results.CONTRACT)]
    return runner(argv, timeout, cwd=str(project_dir), env=env)


@dataclass(frozen=True)
class Seams:
    """Everything the pass reaches outside itself -- the clock, the input idle counter,
    git, the spawn, and where results land -- so a test replaces it in one argument."""

    root: Path = REPO_ROOT
    idle: Idle = idle_seconds
    now: Clock = _dt.datetime.now
    sleep: Sleep = time.sleep
    git_for: Callable[[Path], Git] = sweep.git_for
    runner: Callable[..., object] = sweep.run_bounded
    # This machine, spelled as `hosts` is matched against.
    host: str = field(default_factory=rc_config.harness_events.host_name)
    # Free disk on the checkouts' drive (`job_claims.disk_refusal`).
    disk: Callable[[], int | None] = job_claims.disk_here
    # The other hosts with a fresh worker heartbeat (`live_hosts`), for `tested_here`.
    alive: Callable[[Path, str], frozenset[str] | None] = lambda root, host: live_hosts(root, host)
    # Why this PC cannot run the checkout's tier now (`machine_unready`), or "".
    machine: Callable[[Path], str] = machine_unready


def robo_qa_all(checkouts: Path, names: list[str], seams: Seams) -> list[str]:
    """Robo QA for each project tested here, after the health check has judged it."""
    return robo_qa.tend_all(
        checkouts, names, robo_qa.Seams(root=seams.root, git_for=seams.git_for, now=seams.now)
    )


def audit_changes(checkouts: Path, names: list[str], seams: Seams) -> list[str]:
    """The audit trail of every change (`change_audit.py`), for every registered project
    checked out here, not only those tested here: the trail is of the changes, and a
    stage this PC cannot see is recorded as having no result here."""
    every = list(dict.fromkeys([*names, *registered()]))
    return change_audit.audit_all(checkouts, every, change_audit.Seams(root=seams.root))


def health_all(checkouts: Path, names: list[str], seams: Seams) -> list[e2e_results.Result]:
    """The health of the projects this PC owns, and of every other registered one the
    checks pinned to this PC by `on` (`runtime_health.check_all`): their owner passes
    those over, so nowhere else measures them."""
    others = [name for name in registered() if name not in names]
    return runtime_health.check_all(checkouts, names, seams, others)


# What every fire does before any test tier, idle or not, in this order: what merged is
# deployed, the installed programs' health is read, robo QA judges what passed, and the
# trail of every change records what each of those said.
FireStep = Callable[[Path, list[str], Seams], object]
EVERY_FIRE: tuple[FireStep, ...] = (
    deploy_merged.deploy_all,
    health_all,
    robo_qa_all,
    audit_changes,
)


def run_project(
    name: str, project_dir: Path, timeout: float, seams: Seams | None = None
) -> e2e_results.Result:
    """One project, prepared, run and recorded: its result file and its output."""
    seams = seams or Seams()
    clock = seams.now

    def stamp() -> str:
        return clock().isoformat(timespec="seconds")

    git = seams.git_for(project_dir)
    base = tb.detect_default_branch(git, fallback="main")
    result = e2e_results.Result(
        project=name, status=e2e_results.SKIPPED, base=base, started=stamp()
    )
    sha, why = prepare(git, base)
    if why:
        return record_skip(result, why, seams)
    if runs_in_ci(project_dir):
        clear_skip(name, seams.root)
        # Recorded at the tip, so a red this PC wrote before the move is not left standing.
        result = replace(result, sha=sha, reason=IN_CI, finished=stamp())
        e2e_results.write(result, seams.root)
        return result
    # A PC that cannot run the tier is a skip, never the project's red: past
    # `SKIP_CEILING` the job fails, and the ledger takes it as the machine's.
    why = seams.machine(project_dir)
    if why:
        return record_skip(result, why, seams)
    # A failure still runs the contract: its own red is the honest verdict, and says why.
    # One that is this PC's fault is a skip like a silent engine, and the skip on record is
    # cleared only past it, or each fire would restart the clock `SKIP_CEILING` reads.
    unready = unprovisioned(project_dir, seams.runner)
    why = machines_fault(unready)
    if why:
        return record_skip(result, why, seams)
    clear_skip(name, seams.root)
    done = run_contract(project_dir, timeout, seams.runner)
    output = f"{getattr(done, 'stdout', '') or ''}\n{getattr(done, 'stderr', '') or ''}"
    if unready:
        output = f"provisioning the checkout's .venv failed: {unready}\n{output}"
    code = int(getattr(done, "returncode", 1))
    why = "timed out" if code == sweep.TIMED_OUT else ""
    ended = replace(result, sha=sha, finished=stamp())
    result = e2e_results.verdict(ended, code, output, reason=why)
    e2e_results.record(result, output, seams.root)
    return result


# --- a checkout the tier cannot run in ------------------------------------------------------

# Beside each project's result: since when its checkout has refused the tier, and why.
# Its own file because a skip never replaces a run's verdict (`record_skip`), whose
# record must stay exactly what the run said.
SKIP_FILE = "skipped.json"
# How long a checkout may refuse the tier before the job says so as a failure. A day is
# a person's branch left overnight; tvshell's checkout sat on a merged `land/` branch for
# eleven, every skip a quiet status line, while its runtime health test went unrun.
SKIP_CEILING = _dt.timedelta(days=1)
# The job's last line when one has: `log-wrap.py` files it on the events ledger, whose
# devkit session puts the checkout back. Names the kind first, for the ledger's grouping.
STUCK = "error: the local e2e tier could not run for a day"
# A skip whose reason is a reboot Windows owes (`collector_tasks.REBOOT_STEP`) has a remedy
# a fixer takes over SSH, so it is not left the day a person's dirty checkout gets: on
# alex-pc, 2026-12-19, photolab skipped from 04:40 on a silent engine behind a pending
# reboot while the fix pass held its red for "the next scheduled local run" all day. An
# hour rides out one silent fire; after it the job fails, naming the reboot first.
REBOOT_CEILING = _dt.timedelta(hours=1)
REBOOT_STUCK = "error: the local e2e tier waits on a reboot this PC owes"


def ceiling(why: str) -> _dt.timedelta:
    """How long a skip for `why` may last before the job fails on it."""
    return REBOOT_CEILING if collector_tasks.REBOOT_STEP in why else SKIP_CEILING


def record_skip(result: e2e_results.Result, why: str, seams: Seams) -> e2e_results.Result:
    """`result` recorded as a run the tier could not make, for `why`."""
    name, now = result.project, seams.now()
    note_skip(name, why, seams.root, now)
    result = replace(result, reason=why, finished=now.isoformat(timespec="seconds"))
    last = e2e_results.read(name, seams.root)
    # A verdict stays on record until a run says otherwise: a person's dirty checkout is
    # not a pass, and a fetch that failed over SSH is no reason to forget one (156cfc81).
    if last is None or last.status == e2e_results.SKIPPED:
        e2e_results.write(result, seams.root)
    return result


def _skip_path(name: str, root: Path) -> Path:
    return e2e_results.result_dir(name, root) / SKIP_FILE


def note_skip(name: str, why: str, root: Path, now: _dt.datetime) -> None:
    """Record that `name`'s checkout refused the tier, keeping when it first did."""
    since, _ = skipped_since(name, root)
    path = _skip_path(name, root)
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = (since or now).isoformat(timespec="seconds")
    path.write_text(json.dumps({"since": stamp, "reason": why}) + "\n", encoding="utf-8")


def clear_skip(name: str, root: Path) -> None:
    """The checkout took the tier again: whatever refused it is over."""
    with contextlib.suppress(OSError):
        _skip_path(name, root).unlink()


def skipped_since(name: str, root: Path) -> tuple[_dt.datetime | None, str]:
    """`(since, reason)` of the refusal on record; `(None, "")` for none or unreadable."""
    try:
        record = json.loads(_skip_path(name, root).read_text(encoding="utf-8"))
        return _dt.datetime.fromisoformat(record["since"]), str(record.get("reason", ""))
    except (OSError, ValueError, TypeError, KeyError):
        return None, ""


def stuck(names: Iterable[str], root: Path, now: _dt.datetime) -> list[str]:
    """`<name> (<reason>)` for each of `names` refused the tier for its `ceiling`."""
    found = []
    for name in names:
        since, why = skipped_since(name, root)
        if since is not None and now - since >= ceiling(why):
            found.append(f"{name} ({why}, since {since.isoformat(timespec='minutes')})")
    return found


def exit_for(names: Iterable[str], root: Path, now: _dt.datetime) -> int:
    """0, or 1 with `STUCK` said when a checkout has refused the tier past its `ceiling`:
    `REBOOT_STUCK` when a reboot is what it waits on, so the ledger groups it by that."""
    found = stuck(names, root, now)
    if not found:
        return 0
    kind = REBOOT_STUCK if any(collector_tasks.REBOOT_STEP in line for line in found) else STUCK
    print(f"{kind}: {'; '.join(found)}", file=sys.stderr, flush=True)
    return 1


def record_missing(
    name: str, project_dir: Path, seams: Seams | None = None
) -> e2e_results.Result | None:
    """A project with no tier on origin's tip, recorded; None when origin has one.

    Red when there is a tip to pin it to, so the fix pass sends this project's fixer to
    write the tier. With no `origin/<default>` there is nothing a fixer could branch
    from, so that is recorded as a skip naming why.
    """
    seams = seams or Seams()
    git = seams.git_for(project_dir)
    git("fetch", "--quiet", "origin")
    base = tb.detect_default_branch(git, fallback="main")
    if e2e_results.ok(git("cat-file", "-e", f"origin/{base}:{e2e_results.CONTRACT}")):
        return None
    stamp = seams.now().isoformat(timespec="seconds")
    tip = e2e_results.origin_tip(git, base)
    result = e2e_results.missing_result(name, base, tip, stamp)
    e2e_results.write(result, seams.root)
    return result


# --- the pass -----------------------------------------------------------------------------


def registered() -> list[str]:
    """The project registry."""
    return devkit_project.known_projects()


def assignment(root: Path) -> rc_config.Config:
    """`SETTING`'s `hosts` off the `projects.toml` of the devkit checkout at `root`; no
    hosts for anything absent or broken, which reads as "every machine tests its own"."""
    return rc_config.read_hosts(SETTING, root)


def live_hosts(root: Path, host: str) -> frozenset[str] | None:
    """The other hosts that are not gone (`job_claims.hosts_alive`): a worker beating, or
    any machine seen within `job_claims.OWNER_SILENT_AFTER`; None when origin's
    heartbeats could not be read."""
    return job_claims.hosts_alive(root, time.time(), host)


def tested_here(
    names: list[str],
    host: str,
    root: Path = REPO_ROOT,
    alive: frozenset[str] | None = None,
) -> list[str]:
    """The names `SETTING` assigns this machine, saying where each other one is tested.

    `alive` is `live_hosts`'s answer. A project assigned to a host not in it is tested
    here too: the 2026-11-28 report found every project but tvshell assigned to a laptop
    that had not run anything for days, so the tier ran nowhere and nobody saw. The e2e
    claim keeps a taken-over run to one PC, and a host beating again gets its projects
    back on the next fire. None -- the heartbeats unreadable -- keeps the assignment, and
    so does a call with no `alive`: what installs on or reads this PC is never taken over
    (`own_here`).
    """
    config = assignment(root)
    here, elsewhere = rc_config.assigned_here(config, names, host, verb="tested")
    for line in elsewhere:
        print(line, flush=True)
    if alive is None:
        return here
    for name in names:
        owner = rc_config.host_for(config, name)
        if name not in here and owner and owner not in alive:
            days = job_claims.OWNER_SILENT_AFTER.days
            print(f"{name}: tested here -- {owner} has not been seen in {days} days", flush=True)
            here.append(name)
    return here


def own_here(names: list[str], host: str, root: Path = REPO_ROOT) -> list[str]:
    """The names `SETTING` assigns this machine itself, never taken over from another.

    A deploy installs on this PC and a health check reads what ran on it, so taking one
    over from a silent host does that host's work nowhere and puts its programs here:
    the laptop took tvshell's tier from desktop-ml5f3pj, installed the TV helper and
    started it at every sign-in (2026-12-18). Robo QA uses what was installed, so it
    goes with them. Only the test tier is taken over (`tested_here`), which also says
    where each other project goes, so this says nothing."""
    return rc_config.assigned_here(assignment(root), names, host, verb="tested")[0]


def opted_in(checkouts: Path, names: Iterable[str]) -> tuple[list[str], list[str]]:
    """`(with an e2e tier, without)` among `names`, whose checkouts sit in `checkouts`."""
    having: list[str] = []
    lacking: list[str] = []
    for name in names:
        contract = checkouts / name / e2e_results.CONTRACT
        (having if contract.is_file() else lacking).append(name)
    return having, lacking


def to_run_after_all(checkouts: Path, lacking: Iterable[str], seams: Seams) -> list[str]:
    """Record each checkout lacking the script whose origin lacks it too; return the
    others, whose fast-forward will bring the script in, to be run with the rest."""
    late: list[str] = []
    for name in lacking:
        missing = record_missing(name, checkouts / name, seams)
        if missing is None:
            late.append(name)
        else:
            print(line_for(missing), flush=True)
    return late


line_for = e2e_results.line_for


def run_pass(
    checkouts: Path,
    only: list[str],
    args: argparse.Namespace,
    seams: Seams | None = None,
    run_one: Callable[[str, Path, float, Seams | None], e2e_results.Result] = run_project,
) -> int:
    seams = seams or Seams()
    known = registered()
    unknown = [name for name in only if name not in known]
    if unknown:
        print(f"e2e-pass: not in the project registry: {', '.join(unknown)}", file=sys.stderr)
        return 2
    having, lacking = opted_in(
        checkouts,
        tested_here(only or known, seams.host, seams.root, seams.alive(seams.root, seams.host)),
    )
    having += to_run_after_all(checkouts, lacking, seams)
    deadline = deadline_at(args.until, seams.now())
    need = args.idle_minutes * 60.0
    for name in having:
        idle = args.no_wait or wait_for_idle(
            need, deadline, idle=seams.idle, now=seams.now, sleep=seams.sleep
        )
        if not idle:
            left = ", ".join(having[having.index(name) :])
            print(f"e2e-pass: never idle before {args.until}; not run tonight: {left}")
            return 0
        print(f"{name}: running {e2e_results.CONTRACT}", flush=True)
        result = run_one(name, checkouts / name, args.timeout_minutes * 60.0, seams)
        print(line_for(result), flush=True)
    return 0


def run_health(
    checkouts: Path,
    only: list[str],
    seams: Seams | None = None,
    health: Callable[[Path, list[str], Seams], object] = runtime_health.check_all,
) -> int:
    """The runtime health check alone, for `only` or every project tested here: what
    `run_due` runs after its deploy, with no deploy, no idle wait and no test tier. A
    person's mark wants its answer now, and `run --no-wait` runs only the test tier, so
    without this verb it took the whole `run --due` fire (tvshell #86, fac9ab44). A red
    is a result, recorded as the scheduled run records it, so the exit is 0."""
    seams = seams or Seams()
    known = registered()
    unknown = [name for name in only if name not in known]
    if unknown:
        print(f"e2e-pass: not in the project registry: {', '.join(unknown)}", file=sys.stderr)
        return 2
    names = own_here(only or known, seams.host, seams.root)
    if not names:
        print("e2e-pass: no project named is tested on this machine", file=sys.stderr)
        return 2
    health(checkouts, names, seams)
    return 0


# --- the scheduled run ---------------------------------------------------------------------

# Projects whose tier opens windows on this desktop (tkinter, for one). A person back at
# the keyboard mid-run would find one under their cursor, so these wait for a PC that has
# been left for much longer, and run about once a day. devkit left this set with VS Code:
# its tier drove VS Code's windows, and what is left (the elevated worker's real Win32
# calls, `gh` reads of origin) opens none.
OPENS_WINDOWS = frozenset({"radio"})
WINDOWED_IDLE_MINUTES = 60.0
WINDOWED_GAP = _dt.timedelta(hours=20)
# How long after a run the next may start, however often the tip moves.
GAP = _dt.timedelta(hours=3)
# After a red it is shorter: a fix that merged has moved the tip, and until a run at the
# new one the fix pass holds that red (`fix_plan.is_stale_local`).
RED_GAP = _dt.timedelta(hours=1)


def idle_minutes_for(name: str, asked: float) -> float:
    return max(asked, WINDOWED_IDLE_MINUTES) if name in OPENS_WINDOWS else asked


def not_now(name: str, asked: float, seams: Seams) -> str:
    """Why this PC cannot start `name`'s run at this fire, or ""."""
    if seams.idle() < idle_minutes_for(name, asked) * 60.0:
        return "not idle long enough"
    return job_claims.disk_refusal(seams.disk())


def is_due(name: str, result: e2e_results.Result | None, tip: str, now: _dt.datetime) -> bool:
    """Whether `name` is owed a run at `tip`: never judged there, and not run just now. A
    tip that could not be read is owed nothing."""
    if not tip:
        return False
    if result is None:
        return True
    if result.status != e2e_results.SKIPPED and result.sha == tip:
        return False
    gap = WINDOWED_GAP if name in OPENS_WINDOWS else GAP
    if result.status == e2e_results.FAILED:
        gap = RED_GAP
    try:
        return now - _dt.datetime.fromisoformat(result.finished) >= gap
    except (ValueError, TypeError):
        return True


def tip_of(project_dir: Path, seams: Seams) -> str:
    """origin's tip as it is now, or "" when origin cannot be read."""
    git = seams.git_for(project_dir)
    if not e2e_results.ok(git("fetch", "--quiet", "origin")):
        return ""
    return e2e_results.origin_tip(git, tb.detect_default_branch(git, fallback="main"))


def run_due(
    checkouts: Path,
    args: argparse.Namespace,
    seams: Seams | None = None,
    run_one: Callable[[str, Path, float, Seams | None], e2e_results.Result] = run_project,
    every_fire: Iterable[FireStep] = EVERY_FIRE,
) -> int:
    """What the scheduled job runs, every half hour: `every_fire`, whoever is at the PC
    -- what merged deployed (`deploy_merged.py`), the installed programs' health read
    (`runtime_health.py`), robo QA (`robo_qa.py`) -- then each project owed a run, for as
    long as the PC stays idle.

    Nothing waits here. A PC in use is the next fire's, a half hour on, so a red is
    re-tested the first time its person steps away rather than the next night. Idle is
    asked again before each project, and before the first, so a fire at a PC in use
    tests nothing. The health check follows the deploy, so a fix installed this fire
    starts its window.
    """
    seams = seams or Seams()
    names = tested_here(registered(), seams.host, seams.root, seams.alive(seams.root, seams.host))
    own = own_here(registered(), seams.host, seams.root)
    for step in every_fire:
        step(checkouts, own, seams)
    if seams.idle() < args.idle_minutes * 60.0:
        print("e2e-pass: the PC is in use; the next fire looks again")
        return exit_for(names, seams.root, seams.now())
    role = shared(checkouts, seams)
    due = []
    tips: dict[str, str] = {}
    for name in names:
        last = e2e_results.read(name, seams.root)
        tips[name] = tip_of(checkouts / name, seams)
        if last and last.status != e2e_results.SKIPPED and last.sha == tips[name]:
            # Judged at the tip, so no run is coming to clear a skip made by hand since.
            clear_skip(name, seams.root)
        if is_due(name, last, tips[name], seams.now()):
            due.append(name)
    having, lacking = opted_in(checkouts, due)
    having += to_run_after_all(checkouts, lacking, seams)
    for name in having:
        if why := not_now(name, args.idle_minutes, seams):
            print(f"{name}: {why}; the next fire looks again", flush=True)
            continue
        job = job_id(name, tips.get(name, ""))
        # A run may take focus, so it has the desktop as a session does (110940cb).
        with desktop_lease.held(
            DESKTOP, f"{name}'s end-to-end run", args.timeout_minutes, seams.root
        ) as other:
            if other:
                print(f"{name}: {other}; the next fire looks again", flush=True)
                continue
            if role and (why := not_ours(name, checkouts / name, job, role, seams)):
                print(f"{name}: {why}", flush=True)
                continue
            print(f"{name}: running {e2e_results.CONTRACT}", flush=True)
            result = run_one(name, checkouts / name, args.timeout_minutes * 60.0, seams)
            print(line_for(result), flush=True)
        if role:
            finished(checkouts / name, job, seams.git_for, seams.host)
    return exit_for(names, seams.root, seams.now())


# --- across machines, with no `hosts` ---------------------------------------------------------

# The file a workstation keeps its first sight of each run in (`job_claims.Sightings`).
SIGHTINGS = "e2e"


def job_id(project: str, tip: str) -> str:
    return f"e2e-{project}-{tip[:12]}"


def shared(checkouts: Path, seams: Seams) -> str:
    """This machine's role when it claims each run, else "": it has one
    (`machine_role.py`, in the machine file in `checkouts`) and `SETTING` names no
    `hosts`. Named hosts are a person's assignment and stand; no role is today's
    behaviour, every machine testing its own."""
    if assignment(seams.root).hosts:
        return ""
    return machine_role.role_here(checkouts)


def not_ours(name: str, project_dir: Path, job: str, role: str, seams: Seams) -> str:
    """Why another machine runs `job`, or "" with it claimed here: a workstation's window
    for a worker, then the claim. A claim that could not be made fails open, as the medium
    tier's does: a commit tested twice costs a run, one tested nowhere hides a red."""
    sightings = job_claims.Sightings(seams.root, SIGHTINGS, seams.host)
    if why := sightings.hold(role, job, project=name):
        return why
    attempt = job_claims.claim(seams.git_for(project_dir), job, job_claims.E2E, seams.host)
    if attempt.outcome == job_claims.LOST:
        return f"claimed by {attempt.holder or 'another machine'}"
    if attempt.outcome == job_claims.FAILED:
        print(f"{name}: claim failed open -- {attempt.said[:120]}", flush=True)
    return ""


def finished(project_dir: Path, job: str, git_for=sweep.git_for, host: str = "") -> None:
    """Mark `job`'s claim as a run that happened, so no PC breaks it at the TTL to test
    the same commit again (`job_claims.finish`). A failure is said, not raised: it costs
    the other PC a duplicate run, never a lost one."""
    host = host or rc_config.harness_events.host_name()
    if not job_claims.finish(git_for(project_dir), job, job_claims.E2E, host):
        print(f"{job}: could not mark the claim finished", flush=True)


def status() -> int:
    for name in registered():
        result = e2e_results.read(name)
        if result is None:
            continue
        print(f"{line_for(result)} ({result.finished or result.started})")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    verbs = parser.add_subparsers(dest="verb", required=True)
    run = verbs.add_parser("run", help="run each project's scripts/e2e.py")
    run.add_argument("projects", nargs="*", help="registered checkouts; none means all")
    run.add_argument(
        "--due", action="store_true", help="what origin has moved past, while the PC is idle"
    )
    run.add_argument("--no-wait", action="store_true", help="run now, idle or not")
    run.add_argument("--idle-minutes", type=float, default=DEFAULT_IDLE_MINUTES)
    run.add_argument("--until", default=DEFAULT_UNTIL, help="give up waiting at HH:MM")
    run.add_argument("--timeout-minutes", type=float, default=DEFAULT_TIMEOUT_MINUTES)
    health = verbs.add_parser(
        "health", help="run each project's scripts/health.py alone, now, idle or not"
    )
    health.add_argument("projects", nargs="*", help="registered checkouts; none means all")
    verbs.add_parser("status", help="each project's last result")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    if args.verb == "status":
        return status()
    checkouts = sweep.projects_root.projects_root(REPO_ROOT)
    low_priority.lower()
    # Run by hand over SSH, a fetch fails on the global `proactiveAuth` without this.
    git_trust.adopt(checkouts, write=False)
    if args.verb == "health":
        return run_health(checkouts, list(args.projects))
    if args.due:
        return run_due(checkouts, args)
    return run_pass(checkouts, list(args.projects), args)


if __name__ == "__main__":
    sys.exit(main())
