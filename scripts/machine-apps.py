#!/usr/bin/env python3
"""Keep every app on this machine current, unattended: Docker, WSL, Git and all the rest.

**The third thing nothing was moving.** Dependabot moves each repository's dependencies,
`global-tools.py` the global npm tools and the agent CLIs. The apps under all of them --
Docker Desktop, WSL, Git, the GitHub CLI, Node, uv, the VC++ runtimes -- were installed
once by `winget` or by hand and moved by nothing: on 2026-11-30 `winget upgrade` listed
Docker two releases behind, WSL a major behind and the GitHub CLI five releases behind.

**The machine, not a list.** The owner's call, 2026-12-14: every update is the tasks'
job, on every PC. A hand-kept list of the apps a development session stands on is the
thing that went stale -- 7-Zip, Tailscale, VS Code, the .NET runtimes and twenty more sat
behind on every PC under it, and a held new major (WSL 2 to 3) waited for a person who
never came. So the set is read from winget, as `global-tools.py` reads npm's, and a new
major moves like any release. Every move leaves a `roll back with:` line. winget lists no
new major of a package named for its own (`OpenJS.NodeJS.18`), so those are followed by
`elevated_worker.SUCCESSORS`.

**Most of it needs an administrator, and this job is not one.** Per-machine installs go
through the elevated worker's `upgrade-machine-apps` verb, which reads its own
`--scope machine` listing (`elevated_worker.py` has the threat model). Per-user installs,
which the worker would put in the wrong profile, are what winget's `--scope user` listing
names, and are upgraded here, inside `USER_BUDGET`.

**Docker is stopped for its upgrade, and only when nobody is using it.** An upgrade of
Docker Desktop or WSL stops every container. The worker cannot count containers -- Docker's
CLI is never run elevated -- so it holds both while Docker's engine runs, and this job is
what makes the engine not run: when the PC has been idle `IDLE_FOR`, it stops Docker
Desktop with whatever containers run, asks, waits for the worker's answer, and starts
Docker again and each container it stopped, by id (`elevated_stage`). Someone at the PC
holds it, every night; nothing else does. `docker_hold` tells `collectors.py`, which starts
a Docker it finds down, to leave this one down until then.

**Running containers do not hold it.** They once did, for three nights before the fourth
stopped them: a project that keeps its database up (no `[docker] auto_stop`) and the
always-on lake PC have containers up every night, so Docker sat days behind each release
for an outage that came anyway. The owner chose the first night (2026-12-14): the same
20-30 minutes at 05:00, three days sooner.

**uv's Pythons move too** (`upgrade_pythons`): `uv python upgrade` installs the new patch
beside the old and re-points the minor-version junction virtualenvs and `~/.local/bin`
resolve through, so a running interpreter keeps its files and a rollback is
`uv python uninstall <new>`. It re-points them even with nothing to install, and an
interpreter starting in that moment finds no standard library (social-scraper's 05:00 run,
2026-12-15: `No module named 'typing'`), so only a minor version that is behind is named.

**So does a Node nvm installed** (`nvm_node.py`), which winget lists nothing for, **and a uv
its own installer put here** (`upgrade_uv`).

**Being offline is not a failure**, for `global-tools.py`'s reason. Neither is a held app,
nor a worker that is not installed: `elevated_request` notes that request, and
`fix_elevated.py` makes it the one person's step. A worker's failed upgrade reaches the
pass through the worker's own results, so this exits 1 only for what it did itself.

The artifact keeps `RUNS_KEPT` runs with a `roll back with:` line per move, as
`global-tools.py`'s does and for its reason. Read-only by default; `--yes` upgrades.
`scripts/install-machine-apps.py` registers exactly `machine-apps.py --yes`.

Stdlib only, every decision an importable function, tested in `tests/test_machine_apps.py`.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "hooks"))
sys.path.insert(0, str(Path(__file__).resolve().parent / "precommit"))
import docker_hold
import elevated_request
import elevated_worker as worker
import harness_events
import low_priority
import nvm_node
import rc_machine
import worktree_env
from _loader import load_by_path

REPO_ROOT = Path(__file__).resolve().parents[1]

# `install-machine-apps.ARTIFACT` and `schedule_health.ARTIFACTS` name the same file;
# `tests/test_scheduled_jobs.py` checks the three against each other.
ARTIFACT = Path("logs") / "machine-apps.log"

# The history and its trimming are `global-tools.py`'s, so the two artifacts read alike.
_global_tools = load_by_path("global_tools", Path(__file__).resolve().parent / "global-tools.py")
RUNS_KEPT = _global_tools.RUNS_KEPT
RUN_MARKER = _global_tools.RUN_MARKER

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
WINDOWS = os.name == "nt"

VERB = elevated_request.UPGRADE_MACHINE_APPS
# How long nobody may have touched the PC before Docker is stopped under them.
IDLE_FOR = 30 * 60
# The line a night that could not stop Docker leaves.
HELD_FOR = "held Docker and WSL for another night: "
# uv's own listing of the Pythons it manages, and its upgrade of every one of them.
UV_PYTHONS = ("python", "list", "--only-installed", "--managed-python", "--output-format", "json")
UV_UPGRADE = ("python", "upgrade")
# The same listing with what uv could download beside what it has: a row with no `path` is
# not installed. uv lists only each minor version's newest patch there.
UV_AVAILABLE = ("python", "list", "--managed-python", "--output-format", "json")
PYTHONS_TIMEOUT = 600
# Makes uv's junctions ones an SSH login may follow, through a peer that may be slow to answer.
SSH_PYTHON = REPO_ROOT / "scripts" / "install-ssh-python.py"
SSH_TIMEOUT = 300
# What a run with nothing to do says.
CURRENT = "every app is current"
# The worker fires every five minutes and a run is bounded by its 120-minute task limit.
WAIT_FOR = 130 * 60
# No per-user upgrade starts past this; what is left waits for the next night.
USER_BUDGET = 30 * 60
# When the whole pass must be over, from its start: inside the task's own limit
# (`install-machine-apps.TIME_LIMIT`). A user app that outlasts `worker.UPGRADE_TIMEOUT` is
# tried again as the last step with all that is left of it (`finish_slow_apps`): Ollama's
# installer is 2 GB, over half an hour at desktop-b9fc8vp's 1 MB/s, so on 2026-12-15 and
# 16 it was killed midway and begun again from nothing the next night (beebcac6). Last, so
# it delays neither Docker nor another app, and winget itself gives up on a download that
# stops moving.
PASS_BUDGET = 230 * 60
# What `run_command` says of a step it stopped.
TIMED_OUT = "timed out after"
# What winget says while the installer it would run is open in another process: the one a
# stopped try left behind, since ending winget does not end the installer it started.
# 2026-12-25: a loaded PC took 21 minutes to scan Ollama's 2 GB, the first try was stopped
# six minutes into the install, and the second failed on this three minutes before that
# install finished (3283fa48). It is waited out, never ended: an installer killed midway
# leaves an app half replaced.
IN_USE = "0x80070020"
INSTALLER_WAIT = 30 * 60
INSTALLER_POLL = 60
POLL = 30
DOCKER_TIMEOUT = 300
# How long the Docker this job stopped is kept stopped: the worker's answer, and Docker and
# its containers started again after it.
HOLD_FOR = WAIT_FOR + 3 * DOCKER_TIMEOUT
HOLD_WHY = "machine-apps.py stopped it for its upgrade"
# What Windows says when a per-user app may be updated by an administrator alone. The
# worker upgrades those it knows by name (`elevated_worker.PACKAGED_APPS`).
NEEDS_ADMIN = "0x80073d28"
# What winget says of a listed upgrade it has no installer for on this machine: the
# Windows App Runtime frameworks (Microsoft.WindowsAppRuntime.1.5, .1.6) on alex-pc,
# 2026-12-16 to 12-18, failed every night. Windows ships them with the apps that use them,
# so nothing here can take the upgrade, and nothing is owed (234d3473).
NO_INSTALLER = "no applicable installer found"
QUICK_TIMEOUT = 60
# A user app whose install Windows refuses while its own program runs, by the images that
# block it. uv is a portable install: winget deletes `uv.exe` and puts the new one in its
# place, and on 2026-12-01 a running uv made that delete `remove: Access is denied`
# (exit 0x8a150003) -- a failed night every night some session has a `uv run` up. Held
# instead, as the worker holds Git (`elevated_worker.GIT_IMAGES`): the upgrade lands on
# the first night none of these runs.
# Any other portable is blocked by whatever its own package folder holds
# (`portable_images`).
USER_APP_IMAGES = {"astral-sh.uv": frozenset({"uv.exe", "uvx.exe", "uvw.exe"})}
# Where winget keeps each per-user portable, as `<package id>_<source>`.
PACKAGES = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Packages"
# Every running program and the file it runs from, a line each.
RUNNING = (
    *("powershell", "-NoProfile", "-NonInteractive", "-Command"),
    'Get-CimInstance Win32_Process | ForEach-Object { "$($_.Name)|$($_.ExecutablePath)" }',
)
# What uv's own installer leaves to say where it put uv, and what the uv it put there says of
# a newer one. winget lists nothing for that uv, so on alex-pc nobody moved it.
UV_RECEIPT = Path(os.environ.get("LOCALAPPDATA", "")) / "uv" / "uv-receipt.json"
UV_SELF_UPDATE = ("self", "update")
UV_WOULD = re.compile(r"update uv from v?(\S+) to v?(\S+)")
# A command a development session stands on that Windows does not ship and no project
# provisions, with the per-user package that puts it on PATH: installed here when missing,
# then upgraded by the Store like any Store app. PowerShell 7: every agent-terminal tab
# starts `pwsh`, as does `invoke-capped.py --shell powershell`, and on 2026-12-01 a fixer
# on a PC without it could run none of agent-terminal's E2E tests (ledger 7745458d). The
# Store package, not winget's MSI, because the MSI is per-machine and this job is no
# administrator.
USER_INSTALLS = {"pwsh": ("9MZ1SNWT0N5D", "msstore")}

Runner = Callable[[Sequence[str], int], "subprocess.CompletedProcess[str]"]


def run_command(
    argv: Sequence[str], timeout: int = QUICK_TIMEOUT
) -> subprocess.CompletedProcess[str]:
    """Spawn `argv` with no window and a closed stdin; a timeout or a missing program is a
    returncode, since an unattended job's traceback goes nowhere."""
    try:
        return subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            creationflags=NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(list(argv), 1, "", f"{TIMED_OUT} {timeout}s")
    except OSError as exc:
        return subprocess.CompletedProcess(list(argv), 1, "", str(exc))


def read_worker_log(path: str = elevated_request.LOG) -> str:
    """The worker's log, which the user may read; "" when there is none."""
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return ""


@dataclass
class Host:
    """What the pass does to the machine, passed in so a test can do none of it."""

    run: Runner = run_command
    which: Callable[[str], str | None] = shutil.which
    idle: Callable[[], float | None] = rc_machine.user_idle_seconds
    ask: Callable[[str], str] = elevated_request.request
    read_log: Callable[[], str] = read_worker_log
    clock: Callable[[], float] = time.time
    sleep: Callable[[float], None] = time.sleep
    online: Callable[[], bool] = harness_events.resolves
    # Where `docker_hold` keeps its file: `logs/` of this checkout, which `collectors.py` reads.
    logs: Path = REPO_ROOT / "logs"
    packages: Path = PACKAGES
    uv_receipt: Path = UV_RECEIPT


@dataclass
class Report:
    lines: list[str] = field(default_factory=list)
    failed: bool = False
    # What failed, with no version in it: the ledger groups a failed run by these words.
    causes: list[str] = field(default_factory=list)

    def say(self, line: str, failed: bool = False, cause: str = "") -> None:
        self.lines.append(line)
        self.failed = self.failed or failed
        if failed:
            self.causes.append(cause or line.strip().removeprefix("FAILED: ").split(":")[0])


def rollback(app: str, version: str) -> str:
    if app in worker.SUCCESSORS:
        # The old major is another package, and its installer refuses to go under a newer one.
        old = f"{worker.SUCCESSORS[app]}{version.split('.')[0]}"
        return f"uninstall it, then winget install --id {old} --exact --version {version}"
    pinned = f'"{version}"' if " " in version else version
    return f"winget install --id {app} --exact --version {pinned} --force"


# `upgraded <app> <old> -> <new>`, where a version may be `7.1.9 (48550)`.
UPGRADED_LINE = re.compile(r"^\s*upgraded (\S+) (\S+(?: \([^()]*\))?) -> \S+(?: \([^()]*\))?\s*$")


def moved(line: str) -> tuple[str, str] | None:
    """`(app, previous version)` of an `upgraded <app> <old> -> <new>` line, else None."""
    match = UPGRADED_LINE.match(line)
    return (match[1], match[2]) if match else None


def describe_plan(plan: worker.AppsPlan, verb: str = "would upgrade") -> list[str]:
    lines = [f"  {verb} {app} {old} -> {new}" for app, old, new in plan.upgrades]
    return lines + [f"  held {app} {old} -> {new}: {why}" for app, old, new, why in plan.held]


# --- Docker ---------------------------------------------------------------------


def engine_running(run: Runner) -> bool:
    """Whether Docker's engine process is up, asked the way the worker asks it."""
    done = run(worker.DOCKER_RUNNING, QUICK_TIMEOUT)
    return worker.DOCKER_BACKEND.lower() in (done.stdout or "").lower()


def container_ids(docker: str, run: Runner) -> list[str] | None:
    """The ids of the running containers, or None when Docker does not answer."""
    done = run([docker, "ps", "--quiet"], QUICK_TIMEOUT)
    if done.returncode != 0:
        return None
    return [line.strip() for line in (done.stdout or "").splitlines() if line.strip()]


def containers(docker: str, run: Runner) -> int | None:
    """How many containers are running, or None when Docker does not answer."""
    ids = container_ids(docker, run)
    return None if ids is None else len(ids)


def docker_busy(docker: str | None, host: Host) -> str:
    """Why Docker may not be stopped now, or "" when it may. Only asked of a running engine.
    Running containers are no reason: they are stopped with it and started again."""
    if not docker:
        return "Docker's CLI is not on PATH"
    idle = host.idle()
    if idle is None or idle < IDLE_FOR:
        return "someone is using this PC"
    if containers(docker, host.run) is None:
        return "Docker does not answer"
    return ""


# --- the worker -------------------------------------------------------------------


def stamp(when: float) -> str:
    """A moment as the worker's log spells it (`elevated_worker.append_log`)."""
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(when))


def worker_lines(log: str, since: str, verb: str = VERB) -> list[str]:
    """The worker's lines about `verb` logged at or after `since`, stamps stripped."""
    found = []
    for line in log.splitlines():
        when, _, said = line.partition("Z ")
        if when >= since and said.startswith(f"{verb}: "):
            found.append(said.removeprefix(f"{verb}: "))
    return found


def wait_for_worker(since: str, host: Host, wait: int = WAIT_FOR) -> list[str]:
    """The worker's answer to a request made at `since`, or [] when it gave none in time."""
    deadline = host.clock() + wait
    while True:
        said = worker_lines(host.read_log(), since)
        if said or host.clock() >= deadline:
            return said
        host.sleep(POLL)


def asked(said: str) -> bool:
    """Whether `elevated_request.request` left a request the worker will take."""
    return said.startswith(f"{VERB} requested") or said.startswith(f"{VERB} is already waiting")


def stop_docker(
    plan: worker.AppsPlan, docker: str | None, report: Report, host: Host
) -> list[str] | None:
    """Stop an idle running Docker when Docker or WSL is in `plan`: the ids of the
    containers it stopped with it, to start again, or None when it did not stop."""
    wants_docker = plan.wsl_behind or any(app == worker.DOCKER_APP for app, *_ in plan.upgrades)
    if not wants_docker or not engine_running(host.run):
        return None
    busy = docker_busy(docker, host)
    if busy:
        report.say(f"  {HELD_FOR}{busy}")
    if busy or not docker:
        return None
    ids = container_ids(docker, host.run) or []
    # Before the stop, so no `collectors.py` pass finds Docker down and unexplained.
    docker_hold.hold(host.logs, HOLD_WHY, host.clock() + HOLD_FOR)
    done = host.run([docker, "desktop", "stop"], DOCKER_TIMEOUT)
    if done.returncode != 0:
        docker_hold.release(host.logs)
        report.say("  Docker Desktop would not stop, so it and WSL wait for another night")
        return None
    report.say("  stopped Docker Desktop for its upgrade")
    if ids:
        report.say(
            f"  stopped {len(ids)} running container(s) with it: each is started again after"
        )
    return ids


def start_containers(docker: str, ids: list[str], report: Report, host: Host) -> None:
    """Start again the containers `stop_docker` stopped with Docker."""
    if not ids:
        return
    done = host.run([docker, "start", *ids], DOCKER_TIMEOUT)
    down = [] if done.returncode == 0 else still_down(docker, ids, host)
    report.say(
        f"  started {len(ids)} container(s) again"
        if not down
        else f"  containers did not start again: {last_line(done)}",
        failed=bool(down),
    )


def still_down(docker: str, ids: list[str], host: Host) -> list[str]:
    """Which of `ids` are not running after a `docker start` of them failed. A restart
    policy (`unless-stopped`) has the engine start a container itself as Docker Desktop
    comes up, racing that start: 2026-12-11 it failed on one already running again, and
    the night was filed as a failure. A container that runs is started, however it got so."""
    running = set(container_ids(docker, host.run) or [])
    return [one for one in ids if one not in running]


def left_behind(plan: worker.AppsPlan, was_asked: bool, answer: Sequence[str]) -> list[str]:
    """A `held` line for each app of `plan` a request moved nothing for, so `nights_behind`
    counts it: the worker's own lines name an app only when its own listing did, and that
    listing, read as SYSTEM, once had neither WSL nor qBittorrent."""
    named: set[str] = set()
    if not was_asked:
        why = "the worker was not asked"
    elif not answer:
        why = "the worker did not answer"
    elif any(line.endswith(worker.DROPPED) for line in answer):
        why = "the worker's rate limit dropped the request"
    elif worker.LEFT_ALONE in answer:
        why = "the worker found nothing behind"
    else:
        why = "the worker did not name it"
        named = {word.rstrip(":") for line in answer for word in line.split()}
    lines = [
        f"held {app} {old} -> {new}: {why}" for app, old, new in plan.upgrades if app not in named
    ]
    if plan.wsl_behind and worker.WSL_APP not in named:
        lines.append(f"held {worker.WSL_APP}: {why}")
    return lines


def elevated_stage(plan: worker.AppsPlan, report: Report, host: Host) -> None:
    """Ask the worker for the per-machine upgrades, stopping and restarting an idle Docker
    around it when Docker or WSL is among them, and the containers stopped with it."""
    docker = host.which("docker")
    stopped = stop_docker(plan, docker, report, host)
    since = stamp(host.clock())
    said = host.ask(VERB)
    report.say(f"  elevated: {said}")
    answer = wait_for_worker(since, host) if asked(said) else []
    if asked(said) and not answer:
        report.say(f"  the worker did not answer within {WAIT_FOR // 60} minutes")
    for line in answer:
        report.say(f"  {line}")
        previous = moved(line)
        if previous:
            report.say(f"    roll back with: {rollback(*previous)}")
    for line in left_behind(plan, asked(said), answer):
        report.say(f"  {line}")
    if stopped is not None and docker:
        if asked(said) and not answer:
            report.say("  Docker Desktop left stopped: the worker may still be upgrading it", True)
            return
        # Desktop outlives this job and would keep its below-normal priority for good.
        low_priority.normal()
        done = host.run([docker, "desktop", "start"], DOCKER_TIMEOUT)
        report.say(
            "  started Docker Desktop again"
            if done.returncode == 0
            else f"  Docker Desktop did not start again: {last_line(done)}",
            failed=done.returncode != 0,
        )
        if done.returncode == 0:
            start_containers(docker, stopped, report, host)
        # Last, and after a failed start too: reviving that Docker is `collectors.py`'s.
        docker_hold.release(host.logs)


# --- the pass ---------------------------------------------------------------------


def last_line(done: subprocess.CompletedProcess[str]) -> str:
    lines = [line.strip() for line in f"{done.stdout}\n{done.stderr}".splitlines() if line.strip()]
    return lines[-1] if lines else f"exit {done.returncode}"


def running_images(run: Runner) -> dict[str, set[str]] | None:
    """The programs running, by lower-cased image name: the paths each runs from, "" for one
    Windows would not say. None when the list could not be read."""
    done = run(RUNNING, QUICK_TIMEOUT)
    if done.returncode != 0 or not (done.stdout or "").strip():
        return None
    images: dict[str, set[str]] = {}
    for line in done.stdout.splitlines():
        name, _, path = line.strip().partition("|")
        if name:
            images.setdefault(name.lower(), set()).add(path)
    return images


def runs_from(path: str, root: Path) -> bool:
    """Whether a program running from `path` is a file under `root`, through a link too. One
    whose path is not known may be."""
    return not path or any(root in Path(one).parents for one in (path, os.path.realpath(path)))


def portable_images(app: str, packages: Path) -> frozenset[str]:
    """The lower-cased names of the programs whose running blocks an upgrade of `app`:
    those `USER_APP_IMAGES` names and, for a winget portable, every one in its package
    folder; none for an app with an installer of its own.

    9b3bc281: Syncthing runs all day, so on 2026-12-15 its upgrade failed as uv's had. By
    then winget had deleted the link it is started by, and the next restart would have
    found no program: held by name, each portable had to break once first."""
    found = {
        path.name.lower()
        for folder in packages.glob(f"{app}_*")
        for path in folder.rglob("*")
        if path.suffix.lower() == ".exe"
    }
    return USER_APP_IMAGES.get(app, frozenset()) | found


def app_busy(own: frozenset[str], images: dict[str, set[str]] | None, root: Path) -> str:
    """Why an app blocked by `own` (`portable_images`) running from under `root` may not be
    upgraded now, or "" when it may. Not knowing what runs reads as busy for an app that
    anything blocks: a held night costs less than a failed one.

    By path, not name: alex-pc has Claude Code twice, winget's unused, and the other one,
    which runs all day, held winget's every night (2026-12-29 and 30)."""
    if not own:
        return ""
    if images is None:
        return "the running processes could not be listed"
    found = [n for n in sorted(own) if any(runs_from(path, root) for path in images.get(n, ()))]
    return f"{', '.join(found)} is running" if found else ""


def report_upgrade(
    upgrade: tuple[str, str, str],
    done: subprocess.CompletedProcess[str],
    report: Report,
) -> bool:
    """Say how one per-user upgrade ended. True when only an administrator may do it."""
    app, old, new = upgrade
    if (done.returncode & 0xFFFFFFFF) in worker.WINGET_FINE:
        report.say(f"  upgraded {app} {old} -> {new}")
        report.say(f"    roll back with: {rollback(app, old)}")
    elif NEEDS_ADMIN in f"{done.stdout}{done.stderr}".lower():
        report.say(f"  held {app} {old} -> {new}: only an administrator may update it")
        return True
    elif NO_INSTALLER in f"{done.stdout}{done.stderr}".lower():
        report.say(f"  skipped {app} {old} -> {new}: winget has no installer for it here")
    else:
        line = f"  FAILED {app} {old} -> {new}: {last_line(done)}"
        report.say(line, failed=True, cause=f"{app} did not upgrade")
    return False


def finish_slow_apps(
    winget: str, slow: Sequence[tuple[str, str, str]], deadline: float, report: Report, host: Host
) -> None:
    """Try each upgrade that outlasted `worker.UPGRADE_TIMEOUT` once more, with what is left
    before `deadline`. With no more than that timeout left, it would only end the same
    way, so it is a failure unstarted. An installer the first try left running is given
    `INSTALLER_WAIT` to let go of its files (`IN_USE`); winget then finds nothing to
    upgrade where that installer finished, which is an upgrade done."""
    for upgrade in slow:
        left = int(deadline - host.clock())
        if left > worker.UPGRADE_TIMEOUT:
            argv = worker.upgrade_argv(winget, upgrade[0], upgrade[2], worker.USER_SCOPE)
            give_up = min(deadline - worker.UPGRADE_TIMEOUT, host.clock() + INSTALLER_WAIT)
            done = host.run(argv, left)
            while (
                done.returncode
                and IN_USE in f"{done.stdout}{done.stderr}".lower()
                and host.clock() + INSTALLER_POLL < give_up
            ):
                host.sleep(INSTALLER_POLL)
                done = host.run(argv, int(deadline - host.clock()))
        else:
            said = f"{TIMED_OUT} {worker.UPGRADE_TIMEOUT}s, and no time was left to try again"
            done = subprocess.CompletedProcess([], 1, "", said)
        report_upgrade(upgrade, done, report)


def upgrade_user_apps(
    winget: str, plan: worker.AppsPlan, report: Report, host: Host
) -> tuple[list[str], list[tuple[str, str, str]]]:
    """Upgrade each per-user app of `plan`, bar one whose own program runs, until
    `USER_BUDGET` has gone. Returns those only an administrator may update, held here for
    the worker, and the upgrades that ran out of time, for `finish_slow_apps`."""
    refused = []
    slow = []
    own = {app: portable_images(app, host.packages) for app, *_ in plan.upgrades}
    images = running_images(host.run) if any(own.values()) else {}
    started = host.clock()
    for app, old, new in plan.upgrades:
        # `Links`, beside `Packages`, is where winget puts the link each portable starts by.
        busy = app_busy(own[app], images, host.packages.parent)
        if not busy and host.clock() - started > USER_BUDGET:
            busy = "out of time, left for the next night"
        if busy:
            report.say(f"  held {app} {old} -> {new}: {busy}")
            continue
        argv = worker.upgrade_argv(winget, app, new, worker.USER_SCOPE)
        done = host.run(argv, worker.UPGRADE_TIMEOUT)
        if done.returncode and done.stderr.startswith(TIMED_OUT):
            report.say(f"  slow {app} {old} -> {new}: {done.stderr}, tried again last")
            slow.append((app, old, new))
        elif report_upgrade((app, old, new), done, report):
            refused.append(app)
    return refused, slow


def install_argv(winget: str, app: str, source: str) -> tuple[str, ...]:
    """One `USER_INSTALLS` package, unattended, from the source that carries it."""
    return (
        winget,
        "install",
        "--id",
        app,
        "--exact",
        "--source",
        source,
        *worker.WINGET_INSTALL,
        *worker.WINGET_QUIET,
    )


def install_missing(winget: str, yes: bool, report: Report, host: Host) -> None:
    """Install each `USER_INSTALLS` package whose command is not on PATH; one already
    there, from any installer, is left alone."""
    for command, (app, source) in USER_INSTALLS.items():
        if host.which(command):
            continue
        if not yes:
            report.say(f"  would install {app}: {command} is not on PATH")
            continue
        done = host.run(install_argv(winget, app, source), worker.UPGRADE_TIMEOUT)
        if (done.returncode & 0xFFFFFFFF) in worker.WINGET_FINE:
            report.say(f"  installed {app}: {command} was not on PATH")
        else:
            report.say(f"  FAILED to install {app} for {command}: {last_line(done)}", failed=True)


def read_listing(winget: str, report: Report, host: Host, scope: str = "") -> str:
    """winget's upgrade listing of `scope` (every scope by default), or "" once `report`
    says why there is none: offline is said and not failed, anything else is a failure."""
    done = host.run(worker.listing_argv(winget, scope), worker.LISTING_TIMEOUT)
    if done.returncode == 0 and (done.stdout or "").strip():
        return done.stdout
    offline = not host.online()
    named = f"winget's {scope} listing" if scope else "winget's listing"
    report.say(
        f"  {'offline' if offline else 'FAILED'}: {named}: {last_line(done)}",
        failed=not offline,
    )
    return ""


def uv_pythons(uv: str, host: Host, listing: Sequence[str] = UV_PYTHONS) -> set[str] | None:
    """The versions of the Pythons uv manages, or None when uv's listing cannot be read.
    With `UV_AVAILABLE`, the ones it could install as well."""
    done = host.run([uv, *listing], QUICK_TIMEOUT)
    if done.returncode != 0:
        return None
    try:
        rows = json.loads(done.stdout or "[]")
    except ValueError:
        return None
    if not isinstance(rows, list):
        return None
    return {
        row["version"]
        for row in rows
        if isinstance(row, dict)
        and isinstance(row.get("version"), str)
        # uv lists PyPy and GraalPy here too, under the Python version each speaks.
        and row.get("implementation", "cpython") == "cpython"
    }


def version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", version))


def minor_of(version: str) -> str:
    return ".".join(version.split(".")[:2])


def pythons_behind(uv: str, installed: set[str], host: Host) -> list[str] | None:
    """The minor versions of `installed` uv has a newer patch of, sorted, or None when its
    listing cannot be read. A version that is not a final release (`3.16.0a2`) is no patch."""
    listed = uv_pythons(uv, host, UV_AVAILABLE)
    if listed is None:
        return None
    final = {version for version in listed if re.fullmatch(r"\d+(\.\d+)+", version)}
    moves = python_moves(installed, final | installed)
    return sorted({minor_of(old) for old, new in moves if version_key(new) > version_key(old)})


def python_moves(before: set[str], after: set[str]) -> list[tuple[str, str]]:
    """`(old, new)` for each version `after` gained on a minor `before` already had: the
    newest of that minor before, so the line says what the junction pointed at."""
    moves = []
    for new in sorted(after - before, key=version_key):
        olds = [old for old in before if minor_of(old) == minor_of(new)]
        if olds:
            moves.append((max(olds, key=version_key), new))
    return moves


def self_installed(uv: str, receipt: Path) -> bool:
    """Whether uv's own installer put `uv` where it is, so `uv self update` is what moves
    it: any other uv refuses that, and winget or pip moves it."""
    try:
        said = json.loads(receipt.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return False
    prefix = said.get("install_prefix") if isinstance(said, dict) else None
    return isinstance(prefix, str) and Path(prefix) == Path(uv).parent


def upgrade_uv(yes: bool, report: Report, host: Host) -> None:
    """`uv self update` for a uv its own installer put here (`self_installed`), held while
    that uv runs, since the update replaces its file. Offline is said and not failed."""
    uv = host.which("uv")
    if not uv or not self_installed(uv, host.uv_receipt):
        return
    asked_uv = host.run([uv, *UV_SELF_UPDATE, "--dry-run"], QUICK_TIMEOUT)
    newer = UV_WOULD.search(f"{asked_uv.stdout}\n{asked_uv.stderr}")
    done = asked_uv
    if asked_uv.returncode == 0:
        if not newer:
            return
        move = f"uv {newer[1]} -> {newer[2]}"
        if not yes:
            report.say(f"  would upgrade {move}")
            return
        own = USER_APP_IMAGES["astral-sh.uv"]
        if busy := app_busy(own, running_images(host.run), Path(uv).parent):
            report.say(f"  held {move}: {busy}")
            return
        done = host.run([uv, *UV_SELF_UPDATE, newer[2]], PYTHONS_TIMEOUT)
        if done.returncode == 0:
            report.say(f"  upgraded {move}")
            report.say(f"    roll back with: uv self update {newer[1]}")
            return
    offline = not host.online()
    said = "offline" if offline else "FAILED"
    report.say(f"  {said}: uv self update: {last_line(done)}", failed=not offline)


def upgrade_pythons(yes: bool, report: Report, host: Host) -> None:
    """`uv python upgrade` over each uv-managed Python that is behind, and no other: it
    re-points a current one's junction too, under whatever starts then. Each move is said
    with its rollback. No uv or no uv-managed Python is nothing to do; offline is said and
    not failed."""
    uv = host.which("uv")
    if not uv:
        return
    before = uv_pythons(uv, host)
    if before is None:
        report.say("  FAILED: uv's list of its Pythons could not be read", failed=True)
        return
    if not before:
        return
    behind = pythons_behind(uv, before, host)
    if behind is None:
        report.say("  FAILED: uv's list of newer Pythons could not be read", failed=True)
        return
    if not behind:
        return
    if not yes:
        report.say(f"  would run uv python upgrade {' '.join(behind)}")
        return
    done = host.run([uv, *UV_UPGRADE, *behind], PYTHONS_TIMEOUT)
    if done.returncode != 0:
        offline = not host.online()
        report.say(
            f"  {'offline' if offline else 'FAILED'}: uv python upgrade: {last_line(done)}",
            failed=not offline,
        )
        return
    for old, new in python_moves(before, uv_pythons(uv, host) or before):
        report.say(f"  upgraded Python {old} -> {new} (uv)")
        report.say(f"    roll back with: uv python uninstall {new}")
    # uv has just made each junction again, unelevated, and an SSH login is refused those.
    # Said, not failed: `installers.py` runs the same script daily and files its failure.
    relinked = host.run([worktree_env.console_python(), str(SSH_PYTHON), "--yes"], SSH_TIMEOUT)
    report.say(f"  {last_line(relinked)}")


def run_pass(yes: bool, host: Host, windows: bool = WINDOWS) -> Report:
    """One night's pass."""
    report = Report()
    if not windows:
        report.say("  Windows-only; nothing to do here")
        return report
    deadline = host.clock() + PASS_BUDGET
    upgrade_uv(yes, report, host)
    upgrade_pythons(yes, report, host)
    nvm_node.upgrade(yes, report, host)
    winget = host.which("winget")
    if not winget:
        report.say("  winget is not on PATH: install App Installer from the Microsoft Store", True)
        return report
    listing = read_listing(winget, report, host)
    if not listing:
        return report
    mine = read_listing(winget, report, host, worker.USER_SCOPE)
    users = worker.plan_apps(mine, winget)
    # What is not a per-user install is the worker's; it reads its own listing to act.
    machines = worker.with_successors(
        worker.plan_apps(listing, winget, leave=tuple(worker.parse_listing(mine))),
        lambda argv, timeout: host.run(argv, timeout).stdout,
    )
    if not yes:
        report.lines += describe_plan(users) + describe_plan(machines)
        if machines.wsl_behind:
            report.say("  would update WSL")
        install_missing(winget, False, report, host)
        report.say("  dry run -- pass --yes to upgrade")
        return report
    refused, slow = upgrade_user_apps(winget, users, report, host)
    install_missing(winget, True, report, host)
    if machines.upgrades or machines.wsl_behind or refused:
        elevated_stage(machines, report, host)
    finish_slow_apps(winget, slow, deadline, report, host)
    if not report.lines:
        report.say(f"  {CURRENT}")
    return report


# --- how long the job left an app behind ----------------------------------------------

# Who a held or failed line is about: `held <app> ...` or `FAILED [(why)] <app> ...`.
BEHIND_LINE = re.compile(r"^\s*(?:held|FAILED(?: \([^)]*\))?) ([A-Za-z0-9][^\s:]*)")


def behind_in(run: str) -> set[str]:
    """The apps a run of the artifact left behind: held or failed, WSL included, bar one
    upgraded later in the same run, as the worker does what the per-user stage may not."""
    found = set()
    for line in run.splitlines():
        match = BEHIND_LINE.match(line)
        if match and worker.ID_SHAPE.match(match[1]):
            found.add(match[1])
        elif previous := moved(line):
            found.discard(previous[0])
    return found


def nights_behind(previous: str) -> dict[str, int]:
    """How many pass days in a row the newest runs left each app behind, newest first as
    `write_artifact` keeps them. An app current on the newest run is not here. A day
    counts once however many runs it had: an idle retry (`due`) is not another night."""
    runs = previous.split(f"\n{RUN_MARKER}") if previous.strip() else []
    streak: dict[str, int] = {}
    counted: dict[str, set[object]] = {}
    still = None
    for index, run in enumerate(runs):
        left = behind_in(run)
        still = left if still is None else still & left
        if not still:
            break
        stamp_at = RUN_STAMP.search(run if index == 0 else RUN_MARKER + run)
        day: object = (
            day_start(_dt.datetime.strptime(stamp_at[1], "%Y-%m-%d %H:%M")).date()
            if stamp_at
            else index
        )
        for app in still:
            if day not in counted.setdefault(app, set()):
                counted[app].add(day)
                streak[app] = streak.get(app, 0) + 1
    return streak


def measure(previous: str) -> list[str]:
    """This PC's job by its own log: the longest run of nights any app was left behind, and
    how many apps the newest run left. The owner's check asks every PC's winget instead."""
    streak = nights_behind(previous)
    worst = max(streak.values(), default=0)
    lines = [f"  {app}: {nights} night(s)" for app, nights in sorted(streak.items())]
    return [*lines, f"nights_behind = {worst}", f"apps_behind = {len(streak)}"]


# --- when a scheduled fire runs the pass ------------------------------------------

# The hour the day's pass is due from: `install-machine-apps.DEFAULT_TIME`'s, which
# `tests/test_install_machine_apps.py` holds them to.
DAY_STARTS = 5
HELD_FOR_USE = f"{HELD_FOR}someone is using this PC"
RUN_STAMP = re.compile(rf"^{re.escape(RUN_MARKER)}(\d{{4}}-\d\d-\d\d \d\d:\d\d)", re.M)


def day_start(moment: _dt.datetime) -> _dt.datetime:
    """When the pass day holding `moment` began: `DAY_STARTS` today, or yesterday's."""
    start = moment.replace(hour=DAY_STARTS, minute=0, second=0, microsecond=0)
    return start if moment >= start else start - _dt.timedelta(days=1)


def last_run(previous: str) -> tuple[_dt.datetime, str] | None:
    """The newest run in the artifact, `write_artifact` keeping it first: when, and its lines."""
    match = RUN_STAMP.search(previous)
    if match is None:
        return None
    end = previous.find(f"\n{RUN_MARKER}", match.end())
    body = previous[match.end() : end if end >= 0 else len(previous)]
    return _dt.datetime.strptime(match[1], "%Y-%m-%d %H:%M"), body


def due(previous: str, moment: _dt.datetime, idle: float | None) -> str:
    """Why a scheduled fire at `moment` runs the pass, "" when it leaves it.

    The task fires every `install-machine-apps.RETRY_MINUTES` as well as at the day's
    hour, so a PC shut down at night -- whose catch-up runs at boot with someone at it,
    holding Docker -- still finds a moment nobody is. Due once per day, and again only
    when the newest run held Docker for someone who has since been away `IDLE_FOR`; so
    at most twice a day, and an idle retry never holds Docker for use again.
    """
    newest = last_run(previous)
    if newest is None or newest[0] < day_start(moment):
        return "the day's pass"
    if HELD_FOR_USE in newest[1] and idle is not None and idle >= IDLE_FOR:
        return "Docker was held for someone, and the PC is idle now"
    return ""


def read_artifact(root: Path | None = None) -> str:
    """The artifact earlier runs left, "" when there is none."""
    path = (root or REPO_ROOT) / ARTIFACT
    return path.read_text(encoding="utf-8") if path.exists() else ""


def write_artifact(block: str, root: Path | None = None) -> Path:
    path = (root or REPO_ROOT) / ARTIFACT
    path.parent.mkdir(parents=True, exist_ok=True)
    previous = read_artifact(root)
    path.write_text(block + _global_tools.trim(previous, RUNS_KEPT), encoding="utf-8")
    return path


def main(
    argv: Sequence[str] | None = None,
    host: Host | None = None,
    root: Path | None = None,
    now: Callable[[], _dt.datetime] = _dt.datetime.now,
    windows: bool = WINDOWS,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--yes", action="store_true", help="upgrade (default: report only)")
    parser.add_argument(
        "--measure",
        action="store_true",
        help="print how many nights in a row apps were left behind, from the artifact",
    )
    parser.add_argument(
        "--when-due",
        action="store_true",
        help="the scheduled fire: run only when the day's pass, or a retry of what it held, is due",
    )
    options = parser.parse_args(list(argv) if argv is not None else None)
    if options.measure:
        print("\n".join(measure(read_artifact(root))))
        return 0
    host = host or Host()
    if options.when_due:
        why = due(read_artifact(root), now(), host.idle())
        if not why:
            # No artifact write: a fire that does nothing must not count as a run.
            print("machine-apps: not due")
            return 0
        print(f"machine-apps: due: {why}")
    report = run_pass(options.yes, host, windows)
    block = "\n".join([f"{RUN_MARKER}{now().strftime('%Y-%m-%d %H:%M')}", *report.lines]) + "\n"
    path = write_artifact(block, root)
    print(f"machine-apps: {'FAILED' if report.failed else 'done'}; see {path}")
    if report.failed:
        # The reasons too, since `log-wrap.py`'s copy of this output is all another PC
        # mirrors: "timed out after 1800s" was in the artifact alone (beebcac6). Behind a
        # bar, or a `FAILED <app> <version>` line would be read as the cause.
        for line in report.lines:
            print(f"|{line}")
        # What `log-wrap.py` files as the cause. The status line alone filed every failure
        # of this job, whatever it was, as one recurring group (50679cf8).
        print(f"error: {', '.join(sorted(set(report.causes)))}")
    return 1 if report.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
