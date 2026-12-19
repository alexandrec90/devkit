#!/usr/bin/env python3
"""The scheduled-command collectors: one Windows Scheduled Task each, named after it.

A container collector keeps its own clock, so `collectors.py` only has to keep the
container up. A **scheduled** one (`collectors_config.Collector.command`) has no clock of
its own -- social-scraper drives the host's Chrome and the profiles in its checkout -- so the
clock is a task, and this module is everything about that task:

- **Registered by `collectors.py maintain`, not by an installer.** Whether this machine
  runs a collector is its assignment (`run-here`), which changes at runtime; an
  installer is driven by a fixed `TASK_NAME`. So the 15-minute pass that already acts on
  the assignment registers the task on a `run` machine and deletes it on any other, and
  re-registers it the moment the declared cadence drifts -- `devkit_schtasks.run_check`
  against the same document, as every installer does.
- **Named after the collector, never `devkit-`.** It is the project's job, not devkit's,
  so `schedule_health` has to be told about it: devkit's dashboard and the fix pass pass
  `collectors.scheduled_tasks` as `also=`. Each failed fire is filed on the ledger by the
  `log-wrap.py --always` it runs under (`task_document`); a task gone missing, which no
  run can report, is filed by the pass (`fix_loop.unscheduled`).
- **The task runs `collectors.py fire <name>`, not the command itself.** The command is
  read from the workspace file at fire time, so editing it needs no re-registration; the
  wrapper is what keeps the run window-less (`NO_WINDOW` on a console child -- see
  `scripts/windowless-jobs.md`), starts the compose services it `needs`, and writes
  `logs/collector-<name>.log`, which `pythonw.exe` would otherwise send nowhere, with a
  copy of each run under `logs/collector-runs/` (`keep_run`). It exits
  with the command's own code, so the scheduler's `Last Result` is the project's verdict
  and the dashboard reads it through `schedule_health` like any other job.

Tested in `tests/test_collector_tasks.py`.
"""

from __future__ import annotations

import csv
import datetime as _dt
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time as _time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path, PureWindowsPath
from typing import NamedTuple, Protocol

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collectors_config as config
import devkit_schtasks
import sweep

# Every spawn here is reachable from a scheduled task under `pythonw.exe`; see
# `tests/test_scheduled_jobs.py`. Zero off Windows, where the flag does not exist.
NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# The task's limit, and the command's a little inside it, so a wedged run is ended by
# the wrapper -- which records why -- rather than killed by the scheduler, which does not.
TIME_LIMIT = "PT1H"
FIRE_TIMEOUT = 55 * 60
# A collector on a cadence (`minutes`) has its fire end this long before the next fire is
# due, `FIRE_TIMEOUT` or not (`fire_budget`): a task still running when the scheduler
# fires again skips that fire (`IgnoreNew`). The margin covers `spawn`'s reap of a killed
# tree, the diagnostics a failed start runs, and the log the fire writes after.
# 2026-11-07 the 00:00 social-scraper fire's start ran until about 00:48 inside a
# 55-minute bound, skipping the 00:30 fire, and the scrape's own watchdog -- 95% of the
# cycle from the fire -- fired the moment the scrape began (b8e9fd6c, after seven fixes to
# the scrape): nothing in the fire itself knew the cadence.
END_MARGIN = 2 * 60
# The least of a cycle a command is started with once its `needs` are up; a start that
# leaves less is failed instead, naming how long the start took.
LEAST_COMMAND = 60
NEEDS_TIMEOUT = 600
SCHTASKS_TIMEOUT = 60
# The re-ask after a `compose up` failed (`needs_failed`): an engine that answers at
# all answers `docker version` in seconds.
PROBE = 30
# Whether the engine answers, as the server's version. `docker version`, not `docker
# info --format`: info renders its template over a server error and exits 0 with an empty
# version, so on 2026-10-12, with Docker Desktop "unable to start", every fire read its
# engine as answering, never waited for it, and filed "compose up failed for db"
# (08ec2a47, after fifteen resolutions whose silent-engine branch could not be reached).
ENGINE_PROBE = ("docker", "version", "--format", "{{.Server.Version}}")
# Docker Desktop's own account of an engine it stopped. `docker desktop status` prints
# only `stopped`; the backend's answer to it, which its monitor logs whole, carries the
# reason. 2026-10-12: `engine linux/wsl failed to start: ... wsl.exe -l -v --all: ...
# CommandTimedOut` -- WSL itself was hung, which no `docker` command says. So the status
# is asked first, and its logged answer read straight after.
DESKTOP_STATUS = ("docker", "desktop", "status", "--format", "json")
MONITOR_LOG = "monitor.log"
STATE_ANSWER = re.compile(r"S->C \S+ GET /backend/state \([^)]*\): (?P<state>\{.*\})\s*$")
# How much of the monitor log's end is read for that answer: it rotates at 1 MB, and the
# answer to a status asked a moment ago is among its last lines.
MONITOR_TAIL = 256 * 1024
# Windows' WSL service, which every `wsl.exe` call and Docker's engine run under.
# 2026-10-13 it sat in STOP_PENDING for good: `wsl.exe -l -v` timed out, Docker's engine
# could not start, and neither the pass's restart nor its `wsl --shutdown` could end it,
# since stopping a service is an administrator's and the scheduled jobs run unelevated
# (24907f2a, after seventeen resolutions). `sc query` answers whatever state it is in. A
# service is only read as stuck when it is still stopping `WSL_SETTLE` seconds later.
WSL_QUERY = ("sc.exe", "query", "WSLService")
WSL_STOPPING = "STOP_PENDING"
WSL_SETTLE = 30
SERVICE_STATE = re.compile(r"^\s*STATE\s*:\s*\d+\s+(?P<state>\w+)", re.M)
# `harness_triage.PERSON_STEP`, which a test holds this to (`collectors` reuses it).
# Spelled rather than imported, so a collector's fire loads none of the triage reader. The
# stuck service's cause carries it, so its ledger group awaits the person: 063598eb was
# sent to a fixer, whose unelevated session can only re-check it.
PERSON_STEP = "a person's step:"
# The one remedy for a stuck or hung WSL service, named wherever a job finds one
# (`collectors` too): the workspace task that ends it through a UAC prompt, finishes the
# WSL update whose failed install left it stuck, and restarts Docker's engine.
WSL_REMEDY = (
    'run "Docker: Recover Stuck WSL" (`docker-maint.py recover-wsl`, elevated through one '
    "UAC prompt), or reboot"
)
WSL_STUCK = (
    "WSL's service is stuck stopping, so Docker's engine cannot start "
    f"-- {PERSON_STEP} {WSL_REMEDY}"
)
WSL_STUCK_STEP = (
    "WSL's service has been stopping since before this run (WSLService STOP_PENDING), and "
    f"only an administrator can end it: {WSL_REMEDY}"
)
# The registry keys Windows sets while a reboot it needs is owed. 2026-12-19 (0e3de90b):
# WSL had been reinstalled, `wsl --status` said "WSL2 is unable to start since
# virtualization is not enabled" until the reboot `Component Based Servicing` was waiting
# for, and nothing in devkit said so, so a fixer spent its turns finding it. A reboot is
# a fixer's step, not a person's (`harness_triage.PERSON_ONLY`): every PC's SSH login is
# an administrator's.
REBOOT_KEYS = (
    r"SOFTWARE\Microsoft\Windows\CurrentVersion\Component Based Servicing\RebootPending",
    r"SOFTWARE\Microsoft\Windows\CurrentVersion\WindowsUpdate\Auto Update\RebootRequired",
)
REBOOT_STEP = (
    "Windows has a reboot pending (Component Based Servicing or Windows Update), and WSL2 "
    "and Docker's engine may not start until it is taken: reboot this PC over an "
    "administrator's SSH login (`shutdown /r /t 60`) once no agent session or scheduled "
    "job is mid-run"
)
# How long a fire whose `compose up` failed or timed out on a silent engine waits for it, and how
# often it asks, before trying once more (`start_needs`). The collectors pass restarts a
# wedged Docker Desktop (`collectors.revive_engine`), which took four to five minutes on
# 2026-10-08; a fire landing inside one failed at once, "docker compose up failed for db",
# the cause that recurred through fourteen resolutions of other things (74c2ccd2).
ENGINE_WAIT = 360
ENGINE_POLL = 15
# Docker Desktop installing an update of itself: its updater (`Docker Desktop
# Updater-<from> (<to>).exe`) runs `Docker Desktop Installer.exe` and waits for it, and
# the engine is down until the installer starts the new app. 2026-10-09: the backend the
# collectors pass's 19:45 UTC restart relaunched found 4.94.0 and installed it from 19:55
# to 20:28; the scrape fired into it and failed on a silent engine (38b0ffb4), and the
# pass read the half hour as a restart that had not helped (3012d246). Lowercased
# prefixes, matched against `UPDATE_LISTING`'s image names.
UPDATER_IMAGES = ("docker desktop installer", "docker desktop updater")
UPDATE_LISTING = ("tasklist", "/FI", "IMAGENAME eq Docker Desktop*", "/FO", "CSV", "/NH")
# Where Docker Desktop keeps its CLI, which its installer takes off the machine PATH early
# in an update and puts back at the very end, though the new docker.exe is in place all
# that while. 2026-11-05 4.98.0: off at 17:23:17, back at 17:33:41. A process's PATH is
# fixed when it starts, so the 17:30:01 fire had none for its whole life: every poll of
# its `ENGINE_WAIT` said "docker is not on PATH", past 17:36, with the engine up (7c00ca1a,
# after 27 resolutions of the engine under it). `keep_docker_on_path` is why a run does
# not depend on the moment it began.
DOCKER_BIN = r"C:\Program Files\Docker\Docker\resources\bin"
# How long the output of a child already killed at its timeout is waited for.
REAP_TIMEOUT = 30
# `spawn`'s code for a child it ended at its timeout, as `timeout(1)` reports one.
TIMED_OUT = 124
# A failed command whose `needs` did not serve it throughout (`restarted_under`) failed on
# Docker's engine going away under it, not on its own code, and is skipped like a fire
# landing in an update. 2026-10-29 22:11 UTC Docker's WSL VM froze mid-scrape with nothing
# in its log, Desktop came back at 22:19 with the db restarted, and the scrape's crawls had
# given up on the db by then; the eighth ledger filing of one cause (8d30fbea) that no
# fixer could reach: social-scraper's 180 s connect patience was sized to the 15 s
# Desktop crash of f5e12548, and any patience is outlasted by a longer freeze. The next
# fire runs on the restarted engine; one that stays down fails that fire's start, and the
# collectors pass's `revive_engine` owns it. A run whose `needs` served it throughout
# fails as before, whatever its error says.
WENT_AWAY = "this run's failure is the engine's, not the command's -- skipped; the next fire runs"

# A command that cannot import a module Python itself ships ran on an interpreter being
# replaced under it: `uv python upgrade` re-points the folder every virtual environment
# resolves through, and 2026-12-15 social-scraper's 05:00 run began in that moment
# (dd60d3f3: `No module named 'typing'`). The folder is whole again in seconds, so the
# command is run once more after `INTERPRETER_WAIT`; a second failure is its own.
MISSING_MODULE = re.compile(r"^ModuleNotFoundError: No module named '([A-Za-z_]\w*)", re.M)
INTERPRETER_WAIT = 30

# Lines of the command's output the log keeps: the tail, where the error is.
LOG_LINES = 300

# What every collector command runs with on top of this process's environment. The
# command runs in the project's *static* checkout, and a bare `uv run` relocks whenever
# the lock disagrees with what it resolves -- a sibling path dependency that moved is
# enough -- which writes `uv.lock` on the default branch. That is how ibkr_trader's `main`
# held an uncommitted lock from 2026-10-03 on (an interactive `uv run`, not this job, but
# this job runs `uv run` in a checkout every half hour). Frozen, uv installs from the
# lock as committed and never rewrites it.
# Unbuffered, so a Python command this fire ends at its bound keeps what it printed: a
# piped stdout is block-buffered, and the kill drops the buffer. 2026-12-12 00:00
# social-scraper (abc89941) was ended at 1644 s with not one line, not even the
# `waiting` it prints first, so nothing said where it had stopped.
COMMAND_ENV = {"UV_FROZEN": "1", "PYTHONUNBUFFERED": "1"}

# When the scheduler fired, as an ISO UTC timestamp in the command's environment. The
# command's own clock starts minutes later -- the `needs` coming up, `uv run` starting --
# and the next fire is due one interval after *this* moment, not after that one. 45f7adeb:
# social-scraper's 17:30 fire reached its scrape at 17:35:44 (compose 3m24s, uv 2m20s
# under load), so a cycle deadline counted from the scrape's own start ran past 18:00.
FIRED_AT = "DEVKIT_FIRED_AT"
# When this fire will end the command, ISO UTC: what is left of `fire_budget` once the
# `needs` are up. A command with its own watchdog -- one that prints where it is stuck
# before ending itself -- must fire it before this, or the kill takes the run first and
# the log says nothing. abc89941: social-scraper's watchdog sat at 95% of its cycle from
# the fire (00:28:30), the fire's bound ended it at 00:28:01, and four earlier fixes to
# the same timeout had never seen a stack.
ENDS_AT = "DEVKIT_ENDS_AT"


def command_env(
    base: Mapping[str, str] | None = None, extra: Mapping[str, str] | None = None
) -> dict[str, str]:
    """The environment a collector's command runs in: `base` (this process's) plus
    `COMMAND_ENV`, so nothing it runs rewrites the checkout's tracked files, plus `extra`
    (`fire`'s `FIRED_AT`)."""
    return {**(os.environ if base is None else base), **COMMAND_ENV, **(extra or {})}


def fired_env(fired: _dt.datetime) -> dict[str, str]:
    """`FIRED_AT` for a fire at `fired`; a naive time is this machine's local one."""
    return {FIRED_AT: fired.astimezone(_dt.UTC).isoformat(timespec="seconds")}


def ends_env(left: int, now: _dt.datetime | None = None) -> dict[str, str]:
    """`ENDS_AT` for a command bounded to `left` seconds from `now` (this moment)."""
    ends = (now or _dt.datetime.now(_dt.UTC)) + _dt.timedelta(seconds=left)
    return {ENDS_AT: ends.astimezone(_dt.UTC).isoformat(timespec="seconds")}


Runner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]


class Reporter(Protocol):
    """`collectors.Report`'s shape, without importing the module that imports this one."""

    def say(self, line: str) -> None: ...

    def fail(self, line: str) -> None: ...


def task_name(collector: config.Collector) -> str:
    return collector.project


def log_path(name: str) -> Path:
    """The fire's own record, relative to the devkit checkout."""
    return Path(f"logs/collector-{name}.log")


def start_path(name: str) -> Path:
    """When the fire's latest run began, relative to the devkit checkout.

    Written before the command runs, since `log_path` is written only once the run ends:
    a run still going when the scheduler skipped the next fire had left no record of its
    start, so the pass judged it by the skipped fire's time and filed a run begun before
    its fix merged as that fix not holding (4933b284).
    """
    return Path(f"logs/collector-{name}.started")


# Every fire's own log, kept beside the one `log_path` overwrites, `RUNS_KEEP` newest per
# collector: two days of half-hourly fires. `log_path` holds only the latest run, and
# log-wrap's kept copy only failures, so a run that exited 0 on a notice -- a rate limit
# the next cycle failed on -- was gone by the time its failure was triaged, and 1f5d9e99's
# cause had to be rebuilt from social-scraper's own `request_log` table (ba74527c).
RUNS_DIR = "collector-runs"
RUNS_KEEP = 96
RUN_STAMP = "%Y%m%d-%H%M%S"


def runs_glob(name: str) -> str:
    """Where `name`'s earlier fires are kept, as a pattern relative to the devkit checkout."""
    return f"logs/{RUNS_DIR}/{name}-*.log"


def keep_run(root: Path, name: str, text: str, when: _dt.datetime) -> Path | None:
    """Keep `text` as the fire at `when`'s own copy under `root/logs/RUNS_DIR`, and prune
    `name`'s past `RUNS_KEEP`, oldest first by the stamp in the name; the copy's path, or
    None when it could not be written. Best effort: the copy is evidence, never a reason
    to change the fire's exit code."""
    folder = root / "logs" / RUNS_DIR
    mine = re.compile(rf"^{re.escape(name)}-\d{{8}}-\d{{6}}\.log$")
    path = folder / f"{name}-{when.strftime(RUN_STAMP)}.log"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        copies = sorted(p.name for p in folder.iterdir() if mine.match(p.name))
        for old in copies[:-RUNS_KEEP]:
            (folder / old).unlink(missing_ok=True)
    except OSError:
        return None
    return path


def started_at(path: Path) -> _dt.datetime | None:
    """The start recorded at `path` (`start_path`), as naive local time like the
    scheduler's; None when there is none or it does not parse."""
    try:
        when = _dt.datetime.fromisoformat(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None
    return when.astimezone().replace(tzinfo=None) if when.tzinfo else when


def interpreter() -> str:
    """The task's `<Command>`: the window-less twin of a console interpreter.

    Through `windowless`, which resolves a venv's stub to its base install -- so a
    `run-here` typed in a box registers an interpreter that outlives the box.
    """
    return devkit_schtasks.windowless(sweep.console_python())


def task_arguments(root: Path, name: str) -> str:
    """`fire` is named because the default mode is `status`, which runs nothing."""
    script = PureWindowsPath(root) / "scripts" / "collectors.py"
    return f'"{script}" fire {name}'


def wrapper_label(name: str) -> str:
    """The `log-wrap.py` label a fire runs under; it slugs to `scheduled-collector-<name>`,
    clear of the fire's own `collector-<name>.log` (`log_path`)."""
    return f"Scheduled collector: {name}"


def task_document(collector: config.Collector, root: Path, python: str) -> str:
    """The task XML. The working directory is the devkit checkout, where `logs/` is, and
    the fire runs under `log-wrap.py --always` (`devkit_schtasks.logged`), which files
    each failed run on the harness-events ledger, as every devkit job's does."""
    name = task_name(collector)
    return devkit_schtasks.task_xml(
        python,
        devkit_schtasks.logged(wrapper_label(name), python, task_arguments(root, name), root),
        devkit_schtasks.repeating_trigger(collector.minutes),
        time_limit=TIME_LIMIT,
        working_dir=str(PureWindowsPath(root)),
    )


def run_argv(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    """`devkit_schtasks.Runner`: captured, window-less, a spawn failure is a returncode."""
    try:
        return subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            timeout=SCHTASKS_TIMEOUT,
            check=False,
            creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(list(argv), 1, "", str(exc))


def is_registered(name: str, run: Runner) -> bool:
    return run(devkit_schtasks.query_xml_argv(name)).returncode == 0


def interval_tag(collector: config.Collector) -> str:
    return f"<Interval>PT{int(collector.minutes)}M</Interval>"


def check(collector: config.Collector, root: Path, python: str, run: Runner) -> tuple[int, str]:
    """`devkit_schtasks.run_check`, plus the one field it does not compare: the cadence.

    Every installer's interval is a constant, so `drift` never needed the trigger; here
    it is `minutes` in a hand-edited file, and an edit the check could not see would
    never reach the registered task.
    """
    name = task_name(collector)
    code, message = devkit_schtasks.run_check(name, task_document(collector, root, python), run)
    if code != devkit_schtasks.CHECK_CURRENT:
        return code, message
    registered = run(devkit_schtasks.query_xml_argv(name)).stdout or ""
    if interval_tag(collector) not in registered:
        return (
            devkit_schtasks.CHECK_STALE,
            f"schedule: {name} fires on another interval than every {collector.minutes} minutes",
        )
    return code, message


def keep_registered(
    collector: config.Collector, root: Path, python: str, run: Runner, report: Reporter
) -> None:
    """Register the task unless the one registered is already this document."""
    name = task_name(collector)
    document = task_document(collector, root, python)
    code, message = check(collector, root, python, run)
    if code == devkit_schtasks.CHECK_CURRENT:
        report.say(f"{name}: scheduled every {collector.minutes} minutes")
        return
    ok, out = devkit_schtasks.register(name, document, run)
    if ok:
        report.say(f"{name}: registered, every {collector.minutes} minutes ({message})")
    else:
        report.fail(f"{name}: could not register its task -- {out}")


def keep_removed(name: str, run: Runner, report: Reporter) -> None:
    """Delete the task, if there is one: this machine is not the one that runs it."""
    if not is_registered(name, run):
        report.say(f"{name}: not scheduled on this machine")
        return
    result = run(devkit_schtasks.delete_argv(name))
    if result.returncode == 0:
        report.say(f"{name}: removed its scheduled task -- this machine does not run it")
    else:
        detail = (result.stderr or result.stdout or "schtasks failed").strip()
        report.fail(f"{name}: could not remove its scheduled task -- {detail}")


def describe(collector: config.Collector, root: Path, python: str, run: Runner) -> str:
    """Read-only, for `collectors.py status`: is the registered task the current one."""
    code, message = check(collector, root, python, run)
    if code == devkit_schtasks.CHECK_CURRENT:
        return f"scheduled every {collector.minutes} minutes"
    return message.removeprefix("schedule: ")


# --- one fire ----------------------------------------------------------------------


def kill_tree(pid: int) -> str:
    """End `pid` and everything under it; "" when that was done, else why it was not.

    `Popen.kill` ends only the direct child -- `uv` -- and leaves the interpreter and the
    Chrome it drives running, still holding the browser profile's lock, so every later
    fire fails on that lock. `taskkill /T` takes the subtree; elsewhere, the child alone.

    Best effort, never a raise. a4796ff6: on a machine loaded by a wedged
    Docker engine `taskkill` itself ran past its minute, and the `TimeoutExpired` it
    raised replaced the log of the fire that had timed out with a traceback about the
    cleanup. The caller still kills the direct child either way.
    """
    if os.name != "nt":
        return ""
    try:
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            capture_output=True,
            timeout=SCHTASKS_TIMEOUT,
            check=False,
            creationflags=NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        return f"taskkill did not finish within {SCHTASKS_TIMEOUT}s"
    except OSError as exc:
        return f"taskkill could not run: {exc}"
    return ""


def spawn(
    argv: Sequence[str], cwd: Path, timeout: int, env: Mapping[str, str] | None = None
) -> tuple[int, str]:
    """`(exit code, stdout+stderr)`; a spawn that could not happen is a code, not a raise.

    stderr is merged into stdout, so the log keeps the two in the order they were written.
    `env` is added to `command_env`'s.
    """
    try:
        process = subprocess.Popen(
            list(argv),
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=NO_WINDOW,
            env=command_env(extra=env),
        )
    except FileNotFoundError:
        return 127, f"{argv[0]} is not on PATH"
    except OSError as exc:
        return 126, str(exc)
    try:
        out, _ = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        stuck = kill_tree(process.pid)
        process.kill()
        try:
            out, _ = process.communicate(timeout=REAP_TIMEOUT)
        except subprocess.TimeoutExpired:
            # A grandchild taskkill could not end still holds the pipe open, and an
            # unbounded wait here would hold the fire until the scheduler killed it.
            out = ""
        ended = f"ended it, but not its children: {stuck}" if stuck else "ended it and its children"
        return TIMED_OUT, f"{(out or '').strip()}\ntimed out after {timeout}s; {ended}"
    return process.returncode, (out or "").strip()


class Spawner(Protocol):
    """`spawn`'s shape: `(argv, cwd, timeout)`, and `env` for the command itself."""

    def __call__(
        self, argv: Sequence[str], cwd: Path, timeout: int, env: Mapping[str, str] | None = ...
    ) -> tuple[int, str]: ...


def resolve(argv: Sequence[str], which: Callable[[str], str | None] | None = None) -> list[str]:
    """`argv` with its program resolved on PATH, so `uv` finds `uv.exe`; as-is when not
    found, and the spawn then reports exit 127 naming it."""
    found = (which or shutil.which)(argv[0])
    return [found or argv[0], *argv[1:]]


def probe(checkout: Path, run: Spawner) -> tuple[int, str]:
    """`ENGINE_PROBE`'s `(exit code, server version)`: whether the engine answers at all.

    An exit 0 that names no version is no answer either, whatever the CLI's exit code
    says: that is the shape `docker info --format` gave a stopped engine (08ec2a47).
    """
    code, out = run(list(ENGINE_PROBE), checkout, PROBE)
    if code == 0 and not out.strip():
        return 1, "the engine named no server version"
    return code, out


def stop_reason(logs: Path) -> str:
    """Why Docker Desktop's last logged state (`STATE_ANSWER`, in the monitor log under
    `logs`) says its engine is down; "" when that state is running or gives no reason,
    when no state is logged, or when the log cannot be read. Only the latest answer
    counts, so a reason from a stop since recovered is never read as today's."""
    try:
        with (logs / MONITOR_LOG).open("rb") as handle:
            handle.seek(max(0, handle.seek(0, os.SEEK_END) - MONITOR_TAIL))
            tail = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
    for line in reversed(tail.splitlines()):
        hit = STATE_ANSWER.search(line)
        if hit is None:
            continue
        try:
            state = json.loads(hit["state"])
        except ValueError:
            return ""
        if not isinstance(state, dict) or state.get("state") == "running":
            return ""
        reason = state.get("stopReason")
        return reason.strip() if isinstance(reason, str) else ""
    return ""


def desktop_stopped(checkout: Path, run: Spawner, logs: Path) -> str:
    """`stop_reason` for a state asked for now (`DESKTOP_STATUS`); never off Windows."""
    if os.name != "nt":
        return ""
    run(list(DESKTOP_STATUS), checkout, PROBE)
    return stop_reason(logs)


def desktop_said(
    engine: tuple[int, str], checkout: Path, run: Spawner, logs: Path | None
) -> list[str]:
    """The line giving Docker Desktop's reason (`desktop_stopped`) for a silent `engine`,
    said beside the cause `needs_failed` ends on; none where it answers or `logs` is None."""
    if engine[0] == 0 or logs is None:
        return []
    stopped = desktop_stopped(checkout, run, logs)
    return [f"Docker Desktop says its engine stopped: {stopped}"] if stopped else []


def service_state(listing: str) -> str:
    """The state an `sc query` listing gives its service (`STOP_PENDING`), "" for none."""
    hit = SERVICE_STATE.search(listing)
    return hit["state"] if hit else ""


def wsl_stuck(ask: Callable[[], tuple[int, str]], sleep: Callable[[float], None]) -> bool:
    """Whether `ask` (`WSL_QUERY`'s answer) reads WSL's service stopping, and still does
    `WSL_SETTLE` seconds later: a service in an ordinary stop is not read as stuck."""
    for attempt in range(2):
        if attempt:
            sleep(WSL_SETTLE)
        code, out = ask()
        if code != 0 or service_state(out) != WSL_STOPPING:
            return False
    return True


def reboot_pending() -> bool:
    """Whether any of `REBOOT_KEYS` exists; False off Windows and where none can be read."""
    if sys.platform != "win32":
        return False
    import winreg

    for name in REBOOT_KEYS:
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, name):
                return True
        except OSError:
            continue
    return False


def wsl_said(engine: tuple[int, str], checkout: Path, run: Spawner) -> list[str]:
    """`WSL_STUCK_STEP` for a silent `engine` whose WSL service is stuck (`wsl_stuck`),
    else `REBOOT_STEP` where Windows owes a reboot (`reboot_pending`, looked up when called
    so a test can stand it in); none where it answers, and off Windows."""
    if engine[0] == 0 or os.name != "nt":
        return []
    if wsl_stuck(lambda: run(list(WSL_QUERY), checkout, PROBE), _time.sleep):
        return [WSL_STUCK_STEP]
    return [REBOOT_STEP] if reboot_pending() else []


def updater_listed(listing: str) -> bool:
    """Whether a `tasklist /FO CSV` listing names Docker Desktop's updater or installer."""
    rows = csv.reader(io.StringIO(listing))
    return any(row and row[0].strip().lower().startswith(UPDATER_IMAGES) for row in rows)


def desktop_updating(checkout: Path, run: Spawner) -> bool:
    """Whether Docker Desktop is installing an update of itself; never off Windows."""
    if os.name != "nt":
        return False
    code, out = run(list(UPDATE_LISTING), checkout, PROBE)
    return code == 0 and updater_listed(out)


def with_docker_bin(path: str) -> str:
    """`path`, a Windows PATH value, with `DOCKER_BIN` on it: last, where its installer
    puts it, so a docker found earlier still wins. As given when it is already there."""
    entries = [entry for entry in path.split(";") if entry]
    if DOCKER_BIN.lower() in (entry.rstrip("\\").lower() for entry in entries):
        return path
    return ";".join([*entries, DOCKER_BIN])


def keep_docker_on_path() -> None:
    """Put `DOCKER_BIN` on this process's PATH, for every `docker` it runs and every child
    that does, whatever an installer has done to the machine's; never off Windows."""
    if os.name == "nt":
        os.environ["PATH"] = with_docker_bin(os.environ.get("PATH", ""))


def fire_budget(collector: config.Collector) -> int:
    """The seconds one fire of `collector` may take: `FIRE_TIMEOUT`, and for one on a
    cadence no more than its `minutes` less `END_MARGIN`, so it has ended before the
    next fire is due -- but never less than `LEAST_COMMAND`."""
    if collector.minutes <= 0:
        return FIRE_TIMEOUT
    return max(LEAST_COMMAND, min(FIRE_TIMEOUT, collector.minutes * 60 - END_MARGIN))


def too_late(collector: config.Collector, spent: int) -> list[str]:
    """The lines ending a fire that had less than `LEAST_COMMAND` left for its command,
    `spent` seconds into it: the error line names only the kind, which `log-wrap.py`
    files as the cause, and the numbers stay above it."""
    budget = fire_budget(collector)
    return [
        f"{spent}s of this fire's {budget}s were spent before the command could start, "
        "so it was not run: the next fire runs on time instead of being skipped behind it",
        "error: the fire's time ran out before the command could start",
    ]


SPENT = "not run: this fire's time before the next one is spent"


def within(run: Spawner, until: float) -> Spawner:
    """`run` with every call's timeout cut to what is left before `until` (a
    `_time.monotonic` moment), and a call with nothing left not made: `TIMED_OUT`, saying
    so (`SPENT`)."""

    def bounded(
        argv: Sequence[str], cwd: Path, timeout: int, env: Mapping[str, str] | None = None
    ) -> tuple[int, str]:
        left = int(until - _time.monotonic())
        if left <= 0:
            return TIMED_OUT, SPENT
        return run(argv, cwd, min(timeout, left), env)

    return bounded


def await_engine(checkout: Path, run: Spawner, until: float | None = None) -> tuple[int, str]:
    """`probe`, asked every `ENGINE_POLL` seconds until it answers or `ENGINE_WAIT` has
    passed -- or `until` (a `_time.monotonic` moment), when that is sooner; its last
    answer."""
    deadline = _time.monotonic() + ENGINE_WAIT
    if until is not None:
        deadline = min(deadline, until)
    answer = (1, "")
    while (left := deadline - _time.monotonic()) > 0:
        _time.sleep(min(ENGINE_POLL, left))
        answer = probe(checkout, run)
        if answer[0] == 0:
            break
    return answer


class NeedsStart(NamedTuple):
    """`start_needs`'s answer. `engine` is the engine's last answer, None where nobody
    asked -- a start that went through. `updating` is whether Docker Desktop was installing
    an update when the wait for its silent engine began."""

    code: int
    out: str
    engine: tuple[int, str] | None
    updating: bool = False


def start_needs(
    needs: Sequence[str], checkout: Path, run: Spawner, until: float | None = None
) -> NeedsStart:
    """`compose up --wait` of `needs`, over by `until` (a `_time.monotonic` moment) when
    one is given: every call and the wait for the engine are cut to it (`within`).

    A failed start is asked whether the engine answers. A silent one is waited for
    (`await_engine`) and the start tried once more once it answers: a fire landing in a
    Docker Desktop restart is a fire minutes late, not one lost. That holds for a start
    that timed out as much as for one that failed fast: 2026-10-09 the 21:00 fire's
    `up --wait db` hung its whole `NEEDS_TIMEOUT` on an engine the collectors pass was
    resetting, which answered two minutes after the fire gave up (37e9acee). A start that
    timed out on an answering engine is tried once more too: compose itself stalled, with
    the db up and healthy for days, and the next fire's start went through (2b286d27).
    One that failed fast said why, and would say it again. The installer is looked for
    before the wait, since it can be gone by the end of it: 7c00ca1a's finished two
    minutes before the wait did, so asking only afterwards read it as no update at all.
    """
    if until is not None:
        run = within(run, until)
    up = ["docker", "compose", "up", "-d", "--wait", *needs]
    code, out = run(up, checkout, NEEDS_TIMEOUT)
    if code == 0:
        return NeedsStart(code, out, None)
    engine = probe(checkout, run)
    if engine[0] == 0:
        if code != TIMED_OUT:
            return NeedsStart(code, out, engine)
        code, out = run(up, checkout, NEEDS_TIMEOUT)
        return NeedsStart(code, out, None if code == 0 else engine)
    updating = desktop_updating(checkout, run)
    engine = await_engine(checkout, run, until)
    if engine[0] != 0:
        return NeedsStart(code, out, engine, updating)
    code, out = run(up, checkout, NEEDS_TIMEOUT)
    return NeedsStart(code, out, None, updating)


def needs_failed(
    needs: Sequence[str],
    checkout: Path,
    code: int,
    out: str,
    run: Spawner,
    engine: tuple[int, str] | None = None,
) -> list[str]:
    """The log lines for a `compose up --wait` of `needs` that failed, ending on an
    `error:` line naming only the kind, which `log-wrap.py` files as the cause.

    3e8e7f26: `up --wait db` printed nothing for its whole `NEEDS_TIMEOUT` and the log
    asked "is Docker Desktop running?" -- it was, with the db up and healthy for hours,
    and the cause read `timed out after Ns`, the same as the scrape itself running past
    `FIRE_TIMEOUT`. So the engine is asked again (`engine`, when `start_needs` already
    asked it), and on a timeout the services too, so the log says which stalled while the
    evidence still exists. A silent engine is its own cause, whatever compose said.
    """
    names = ", ".join(needs)
    lines = [f"could not start {names} (exit {code}), so the command was not run", ""]
    lines += out.splitlines()[-40:]
    status, answer = engine or probe(checkout, run)
    if status != 0:
        return [
            *lines,
            f"`docker version` did not answer either (exit {status}): {first(answer)}",
            "error: the Docker engine did not answer",
        ]
    if code != TIMED_OUT:
        return [*lines, f"error: docker compose up failed for {names}"]
    _code, state = run(["docker", "compose", "ps", "--all", *needs], checkout, PROBE)
    return [
        *lines,
        f"the Docker engine answers now (server {first(answer)}); {names} as compose sees it:",
        *state.splitlines()[-10:],
        f"error: {names} did not come up healthy within the compose timeout",
    ]


def first(text: str) -> str:
    """`text`'s first line, or a word saying there was none."""
    return (text.strip().splitlines() or ["(nothing)"])[0]


_FRACTION = re.compile(r"\.\d+")


def parse_created(text: str) -> float | None:
    """Docker's `Created` (`2026-10-03T00:16:05.123456789Z`) as a POSIX time; None when it
    is not one. The nanoseconds go: `fromisoformat` takes at most six digits."""
    try:
        when = _dt.datetime.fromisoformat(_FRACTION.sub("", text.strip()).replace("Z", "+00:00"))
    except ValueError:
        return None
    return when.timestamp() if when.tzinfo else None


def restarted_under(needs: Sequence[str], checkout: Path, run: Spawner, since: float) -> str:
    """How `needs` failed to serve a command that began at `since` (a POSIX time) all the
    way through: the engine silent now, one not running, or one started after `since` --
    the engine bringing an `unless-stopped` service back. `""` when every one has run
    since before the command, or when the engine answers but cannot say: only what is
    established excuses a failure (`WENT_AWAY`)."""
    names = ", ".join(needs)
    code, out = run(["docker", "compose", "ps", "-q", *needs], checkout, PROBE)
    if code != 0:
        engine = probe(checkout, run)
        return "" if engine[0] == 0 else f"the Docker engine stopped answering: {first(out)}"
    ids = out.split()
    if len(ids) < len(needs):
        return f"{names} not all running after the command"
    inspect = ["docker", "inspect", "--format", "{{.State.StartedAt}}", *ids]
    code, out = run(inspect, checkout, PROBE)
    starts = [parse_created(line) for line in out.splitlines() if line.strip()]
    if code != 0 or len(starts) != len(ids) or None in starts:
        return ""
    latest = max(start for start in starts if start is not None)
    if latest <= since:
        return ""
    at = _dt.datetime.fromtimestamp(latest, _dt.UTC).strftime("%H:%M:%S")
    return f"{names} started again at {at} UTC, after the command began"


def interpreter_gone(out: str) -> str:
    """The standard-library module a failed command could not import (`MISSING_MODULE`),
    or "" when it named none or one a project installs."""
    missing = (found[1] for found in MISSING_MODULE.finditer(out))
    return next((name for name in missing if name in sys.stdlib_module_names), "")


def run_command(
    command: Sequence[str], checkout: Path, run: Spawner, until: float, stamp: Mapping[str, str]
) -> tuple[int, str, list[str]]:
    """`command`'s `(exit code, output, log lines)`, bounded by `until`: run once more when
    its interpreter was being replaced (`interpreter_gone`) and `LEAST_COMMAND` is left."""
    left = int(until - _time.monotonic())
    code, out = run(resolve(command), checkout, left, {**stamp, **ends_env(left)})
    module = interpreter_gone(out) if code != 0 else ""
    if not module:
        return code, out, []
    _time.sleep(INTERPRETER_WAIT)
    left = int(until - _time.monotonic())
    if left < LEAST_COMMAND:
        return code, out, []
    code, out = run(resolve(command), checkout, left, {**stamp, **ends_env(left)})
    return code, out, [f"ran again: Python's own `{module}` was missing, so it was being replaced"]


def fire(
    collector: config.Collector,
    checkout: Path,
    run: Spawner = spawn,
    fired: _dt.datetime | None = None,
    desktop_logs: Path | None = None,
) -> tuple[int, list[str]]:
    """Run the collector once. `(exit code, log lines)`; the code is the command's own.

    The command is told when the scheduler fired (`FIRED_AT`) -- `fired`, now when None
    -- which is taken before the `needs` come up, since they are part of the cycle. The
    whole fire, counted from its own start, is bounded by `fire_budget`: the start of the
    `needs` is cut to it (`start_needs`' `until`), the command's bound is what is left of
    it once they are up, and a start that leaves less than `LEAST_COMMAND` fails the run
    rather than starting a command into the next fire -- so a start that waited out an
    engine restart still ends inside the task's `TIME_LIMIT` and before the next fire is
    due. The `started:` line says how long the start took. A silent
    engine's log carries Docker Desktop's reason (`stop_reason`) from `desktop_logs`,
    where one is given, and one whose WSL service is stuck (`wsl_said`) is failed on that.

    A `needs` that cannot start because Docker Desktop is installing an update, or was when
    the wait for its engine began (`NeedsStart.updating`), skips this run, exit 0: the
    update is Docker's maintenance, the next fire runs on the new engine, and
    `collectors.revive_engine` fails an update that outlasts its `HOLD_LIMIT`. So does a
    failed command whose `needs` the engine lost under it (`restarted_under`), for
    `WENT_AWAY`'s reason. One whose interpreter was being replaced is run once more
    (`interpreter_gone`).
    """
    stamp = fired_env(fired or _dt.datetime.now(_dt.UTC))
    began = _time.monotonic()
    until = began + fire_budget(collector)
    lines = [f"command: {' '.join(collector.command)}", f"cwd: {checkout}"]
    if not (checkout / ".git").exists():
        return 2, [*lines, f"no checkout at {checkout} -- nothing to run"]
    if collector.needs:
        code, out, engine, updating = start_needs(collector.needs, checkout, run, until)
        if code != 0:
            engine = engine or probe(checkout, run)
            if engine[0] != 0 and (updating or desktop_updating(checkout, run)):
                names = ", ".join(collector.needs)
                return 0, [
                    *lines,
                    "Docker Desktop is installing or has just installed an update, so "
                    f"{names} cannot start: this run is skipped, and the next fire runs on "
                    "the updated engine",
                ]
            *failed, cause = needs_failed(collector.needs, checkout, code, out, run, engine)
            said = desktop_said(engine, checkout, run, desktop_logs)
            stuck = wsl_said(engine, checkout, run)
            cause = f"error: {WSL_STUCK}" if WSL_STUCK_STEP in stuck else cause
            return code, [*lines, *failed, *said, *stuck, cause]
        lines.append(f"started: {', '.join(collector.needs)} in {int(_time.monotonic() - began)}s")
    if int(until - _time.monotonic()) < LEAST_COMMAND:
        return TIMED_OUT, [*lines, *too_late(collector, int(_time.monotonic() - began))]
    since = _dt.datetime.now(_dt.UTC).timestamp()
    code, out, again = run_command(collector.command, checkout, run, until, stamp)
    lines += again
    output = out.splitlines()
    if len(output) > LOG_LINES:
        output = [f"... {len(output) - LOG_LINES} earlier lines dropped", *output[-LOG_LINES:]]
    lines = [*lines, "", *output]
    if code != 0 and collector.needs:
        if gone := restarted_under(collector.needs, checkout, run, since):
            return 0, [*lines, "", f"exit {code}, but {gone}: {WENT_AWAY}"]
    return code, lines


def running(name: str, run: Runner) -> bool:
    """Whether the scheduler has `name`'s task running right now.

    The status column of `/FO CSV`, one row per trigger. A run started by hand beside a
    scheduled one is two processes on one browser profile, and the second dies on its
    lock; nothing else here would stop that, because `IgnoreNew` only governs fires.
    """
    result = run(["schtasks", "/Query", "/TN", name, "/FO", "CSV", "/NH"])
    if result.returncode != 0:
        return False
    rows = csv.reader(io.StringIO(result.stdout or ""))
    return any(row and row[-1].strip().lower() == "running" for row in rows)


def inherited_streams() -> dict:
    """The streams a window-less child must be handed to write where a reader is.

    `docker-maint.inherited_streams` owns the account: `NO_WINDOW` gives the child a
    console of its own, and a child not told otherwise writes into that hidden console.
    `sys.stdout` is None under `pythonw.exe` and has no `fileno` under pytest; both mean
    there is nothing to hand down.
    """
    streams = {}
    for key, stream in (("stdout", sys.stdout), ("stderr", sys.stderr)):
        try:
            stream.fileno()
        except (AttributeError, OSError, ValueError):
            continue
        streams[key] = stream
    return streams


def stream(argv: Sequence[str], cwd: Path) -> int:
    """Run `argv` with its output going straight to this terminal; its exit code."""
    try:
        return subprocess.run(
            list(argv),
            cwd=cwd,
            check=False,
            creationflags=NO_WINDOW,
            env=command_env(),
            **inherited_streams(),
        ).returncode
    except FileNotFoundError:
        print(f"{argv[0]} is not on PATH", flush=True)
        return 127
    except OSError as exc:
        print(str(exc), flush=True)
        return 126


Streamer = Callable[[Sequence[str], Path], int]


def run_once(collector: config.Collector, checkout: Path, run: Streamer = stream) -> int:
    """One run by hand, in the foreground: what `fire` does, minus the capture and the
    timeout, for a person watching the terminal -- a first run, or a check after a change.
    """
    if not (checkout / ".git").exists():
        print(f"no checkout at {checkout} -- nothing to run", flush=True)
        return 2
    if collector.needs:
        print(f"starting {', '.join(collector.needs)} in {checkout}", flush=True)
        code = run(["docker", "compose", "up", "-d", "--wait", *collector.needs], checkout)
        if code != 0:
            print(
                f"could not start {', '.join(collector.needs)} (exit {code}), so the "
                f"command was not run -- is Docker Desktop running?",
                flush=True,
            )
            return code
    print(f"running `{' '.join(collector.command)}` in {checkout}", flush=True)
    return run(resolve(collector.command), checkout)


def render(name: str, code: int, lines: Sequence[str], when: _dt.datetime) -> str:
    """The fire's log: its name, time and exit, then where its earlier runs are kept
    (`keep_run`), since a failure's cause can be in the run before it."""
    head = f"# collector {name} {when.isoformat(timespec='seconds')} -- exit {code}"
    return "\n".join([head, f"# earlier runs: {runs_glob(name)}", *lines, ""])
