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
major moves like any release. Every move leaves a `roll back with:` line.

**Most of it needs an administrator, and this job is not one.** Per-machine installs go
through the elevated worker's `upgrade-machine-apps` verb, which reads its own
`--scope machine` listing (`elevated_worker.py` has the threat model). Per-user installs,
which the worker would put in the wrong profile, are what winget's `--scope user` listing
names, and are upgraded here, inside `USER_BUDGET`.

**Docker is stopped for its upgrade, and only when nobody is using it.** An upgrade of
Docker Desktop or WSL stops every container. The worker cannot count containers -- Docker's
CLI is never run elevated -- so it holds both while Docker's engine runs, and this job is
what makes the engine not run: when the PC has been idle `IDLE_FOR` and no container is up,
it stops Docker Desktop, asks, waits for the worker's answer, and starts Docker again.
`devkit-docker-stop-idle` stops idle stacks at 03:30, so most nights at 05:00 there is
nothing running to wait for. A night that is busy holds Docker and WSL for the next one.

**A stack that never stops cannot hold Docker forever.** A project that keeps its
database up (no `[docker] auto_stop`) had four containers running every night, and Docker
was held from 2026-12-01 on, two releases behind. So after `CONTAINER_NIGHTS` nights in a
row held for containers alone, read from this job's own artifact (`nights_held`), an idle
PC's containers are stopped with Docker and each is started again by id once Docker is
back (`elevated_stage`). Someone at the PC still holds it, every night.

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
import elevated_request
import elevated_worker as worker
import harness_events
import rc_machine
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
# How many nights in a row running containers may hold Docker before they are stopped for
# its upgrade and started again after.
CONTAINER_NIGHTS = 3
# The line a night held for containers leaves, which `nights_held` counts.
HELD_FOR = "held Docker and WSL for another night: "
# What a run with nothing to do says.
CURRENT = "every app is current"
# The worker fires every five minutes and a run is bounded by its 120-minute task limit.
WAIT_FOR = 130 * 60
# No per-user upgrade starts past this; what is left waits for the next night.
USER_BUDGET = 30 * 60
POLL = 30
DOCKER_TIMEOUT = 300
QUICK_TIMEOUT = 60
# A user app whose install Windows refuses while its own program runs, by the images that
# block it. uv is a portable install: winget deletes `uv.exe` and puts the new one in its
# place, and on 2026-12-01 a running uv made that delete `remove: Access is denied`
# (exit 0x8a150003) -- a failed night every night some session has a `uv run` up. Held
# instead, as the worker holds Git (`elevated_worker.GIT_IMAGES`): the upgrade lands on
# the first night none of these runs.
USER_APP_IMAGES = {"astral-sh.uv": frozenset({"uv.exe", "uvx.exe", "uvw.exe"})}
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
        return subprocess.CompletedProcess(list(argv), 1, "", f"timed out after {timeout}s")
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


@dataclass
class Report:
    lines: list[str] = field(default_factory=list)
    failed: bool = False

    def say(self, line: str, failed: bool = False) -> None:
        self.lines.append(line)
        self.failed = self.failed or failed


def rollback(app: str, version: str) -> str:
    return f"winget install --id {app} --exact --version {version} --force"


def moved(line: str) -> tuple[str, str] | None:
    """`(app, previous version)` of an `upgraded <app> <old> -> <new>` line, else None."""
    words = line.split()
    if len(words) == 5 and words[0] == "upgraded" and words[3] == "->":
        return words[1], words[2]
    return None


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


def nights_held(previous: str) -> int:
    """How many of the newest runs in the artifact `previous`, in a row, held Docker for
    running containers. Newest first, as `write_artifact` keeps them."""
    count = 0
    for run in previous.split(f"\n{RUN_MARKER}") if previous.strip() else []:
        held = [line for line in run.splitlines() if HELD_FOR in line]
        if not any("container" in line.split(HELD_FOR, 1)[1] for line in held):
            break
        count += 1
    return count


def docker_busy(docker: str | None, host: Host, nights: int = 0) -> str:
    """Why Docker may not be stopped now, or "" when it may. Only asked of a running engine.
    Running containers hold it for fewer than `CONTAINER_NIGHTS` nights in a row."""
    if not docker:
        return "Docker's CLI is not on PATH"
    idle = host.idle()
    if idle is None or idle < IDLE_FOR:
        return "someone is using this PC"
    count = containers(docker, host.run)
    if count is None:
        return "Docker does not answer"
    if count and nights < CONTAINER_NIGHTS:
        return f"{count} container{'s' if count != 1 else ''} running"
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
    plan: worker.AppsPlan, docker: str | None, report: Report, host: Host, nights: int = 0
) -> list[str] | None:
    """Stop an idle running Docker when Docker or WSL is in `plan`: the ids of the
    containers it stopped with it, to start again, or None when it did not stop."""
    wants_docker = plan.wsl_behind or any(app == worker.DOCKER_APP for app, *_ in plan.upgrades)
    if not wants_docker or not engine_running(host.run):
        return None
    busy = docker_busy(docker, host, nights)
    if busy:
        report.say(f"  {HELD_FOR}{busy}")
    if busy or not docker:
        return None
    ids = container_ids(docker, host.run) or []
    done = host.run([docker, "desktop", "stop"], DOCKER_TIMEOUT)
    if done.returncode != 0:
        report.say("  Docker Desktop would not stop, so it and WSL wait for another night")
        return None
    report.say("  stopped Docker Desktop for its upgrade")
    if ids:
        report.say(
            f"  stopped {len(ids)} running container(s) with it, after {nights} nights held:"
            " each is started again after"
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


def elevated_stage(plan: worker.AppsPlan, report: Report, host: Host, nights: int = 0) -> None:
    """Ask the worker for the per-machine upgrades, stopping and restarting an idle Docker
    around it when Docker or WSL is among them, and the containers stopped with it."""
    docker = host.which("docker")
    stopped = stop_docker(plan, docker, report, host, nights)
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
    if stopped is not None and docker:
        if asked(said) and not answer:
            report.say("  Docker Desktop left stopped: the worker may still be upgrading it", True)
            return
        done = host.run([docker, "desktop", "start"], DOCKER_TIMEOUT)
        report.say(
            "  started Docker Desktop again"
            if done.returncode == 0
            else f"  Docker Desktop did not start again: {last_line(done)}",
            failed=done.returncode != 0,
        )
        if done.returncode == 0:
            start_containers(docker, stopped, report, host)


# --- the pass ---------------------------------------------------------------------


def last_line(done: subprocess.CompletedProcess[str]) -> str:
    lines = [line.strip() for line in f"{done.stdout}\n{done.stderr}".splitlines() if line.strip()]
    return lines[-1] if lines else f"exit {done.returncode}"


def running_images(run: Runner) -> frozenset[str] | None:
    """The lower-cased image names of every running process, or None when `tasklist`
    does not answer."""
    done = run(worker.PROCESSES, QUICK_TIMEOUT)
    if done.returncode != 0 or not (done.stdout or "").strip():
        return None
    return frozenset(
        line.split(",", 1)[0].strip().strip('"').lower()
        for line in done.stdout.splitlines()
        if line.strip()
    )


def app_busy(app: str, images: frozenset[str] | None) -> str:
    """Why `app` may not be upgraded now, or "" when it may. Not knowing what runs reads as
    busy for an app that `USER_APP_IMAGES` names: a held night costs less than a failed one."""
    own = USER_APP_IMAGES.get(app, frozenset())
    if not own:
        return ""
    if images is None:
        return "the running processes could not be listed"
    found = sorted(own & images)
    return f"{', '.join(found)} is running" if found else ""


def upgrade_user_apps(winget: str, plan: worker.AppsPlan, report: Report, host: Host) -> None:
    """Upgrade each per-user app of `plan`, bar one whose own program runs, until
    `USER_BUDGET` has gone."""
    blocked = any(app in USER_APP_IMAGES for app, *_ in plan.upgrades)
    images = running_images(host.run) if blocked else frozenset()
    started = host.clock()
    for app, old, new in plan.upgrades:
        busy = app_busy(app, images)
        if not busy and host.clock() - started > USER_BUDGET:
            busy = "out of time, left for the next night"
        if busy:
            report.say(f"  held {app} {old} -> {new}: {busy}")
            continue
        argv = worker.upgrade_argv(winget, app, new, worker.USER_SCOPE)
        done = host.run(argv, worker.UPGRADE_TIMEOUT)
        if (done.returncode & 0xFFFFFFFF) in worker.WINGET_FINE:
            report.say(f"  upgraded {app} {old} -> {new}")
            report.say(f"    roll back with: {rollback(app, old)}")
        else:
            report.say(f"  FAILED {app} {old} -> {new}: {last_line(done)}", failed=True)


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


def run_pass(yes: bool, host: Host, windows: bool = WINDOWS, previous: str = "") -> Report:
    """One night's pass; `previous` is the artifact as earlier runs left it."""
    report = Report()
    if not windows:
        report.say("  Windows-only; nothing to do here")
        return report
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
    machines = worker.plan_apps(listing, winget, leave=tuple(worker.parse_listing(mine)))
    if not yes:
        report.lines += describe_plan(users) + describe_plan(machines)
        if machines.wsl_behind:
            report.say("  would update WSL")
        install_missing(winget, False, report, host)
        report.say("  dry run -- pass --yes to upgrade")
        return report
    upgrade_user_apps(winget, users, report, host)
    install_missing(winget, True, report, host)
    if machines.upgrades or machines.wsl_behind:
        elevated_stage(machines, report, host, nights_held(previous))
    if not report.lines:
        report.say(f"  {CURRENT}")
    return report


# --- what the owner's check measures ----------------------------------------------

# Who a held or failed line is about: `held <app> ...` or `FAILED [(why)] <app> ...`.
BEHIND_LINE = re.compile(r"^\s*(?:held|FAILED(?: \([^)]*\))?) ([A-Za-z0-9][^\s:]*)")


def behind_in(run: str) -> set[str]:
    """The apps a run of the artifact left behind: held or failed, WSL included."""
    found = set()
    for line in run.splitlines():
        match = BEHIND_LINE.match(line)
        if match and worker.ID_SHAPE.match(match[1]):
            found.add(match[1])
    return found


def nights_behind(previous: str) -> dict[str, int]:
    """How many of the newest runs in a row left each app behind, newest first as
    `write_artifact` keeps them. An app current on the newest run is not here."""
    runs = previous.split(f"\n{RUN_MARKER}") if previous.strip() else []
    streak: dict[str, int] = {}
    still = None
    for run in runs:
        left = behind_in(run)
        still = left if still is None else still & left
        if not still:
            break
        for app in still:
            streak[app] = streak.get(app, 0) + 1
    return streak


def measure(previous: str) -> list[str]:
    """`checks/apps-stay-current.toml`'s readings: the longest run of nights any app was
    left behind, and how many apps the newest run left."""
    streak = nights_behind(previous)
    worst = max(streak.values(), default=0)
    lines = [f"  {app}: {nights} night(s)" for app, nights in sorted(streak.items())]
    return [*lines, f"nights_behind = {worst}", f"apps_behind = {len(streak)}"]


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
    options = parser.parse_args(list(argv) if argv is not None else None)
    if options.measure:
        print("\n".join(measure(read_artifact(root))))
        return 0
    report = run_pass(options.yes, host or Host(), windows, read_artifact(root))
    block = "\n".join([f"{RUN_MARKER}{now().strftime('%Y-%m-%d %H:%M')}", *report.lines]) + "\n"
    path = write_artifact(block, root)
    print(f"machine-apps: {'FAILED' if report.failed else 'done'}; see {path}")
    return 1 if report.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
