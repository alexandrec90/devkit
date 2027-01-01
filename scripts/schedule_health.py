#!/usr/bin/env python3
"""Whether this machine's scheduled devkit jobs are actually running.

**The failure a scheduled job has is silence.** Every other kind announces itself: a
failing test is red, a refused commit prints a hook id, a broken lint run leaves an
artifact. A scheduled job that stops running produces *nothing at all* -- and the
longer it is off, the more normal its absence looks.

That is not hypothetical here. `devkit-worktree-reconcile` was disabled 26 minutes
after it was created and stayed off for five days: 471 missed runs, no error anywhere,
and the only symptom was 26 ephemeral boxes and 5 GB of disk nobody could account for.
Nothing in `logs/` could have reported it, because the job that would have written the
log is the job that was not running.

So this reads the **scheduler's** view rather than the jobs' own output, which is the
only place all but one of these failure modes are visible at all:

| what went wrong | where it shows |
| --- | --- |
| someone disabled it | `Scheduled Task State`, minus what `stood_down` says was meant |
| it ran and failed | `Last Result` |
| it has silently stopped firing | `Last Run Time` against its own cadence |
| it runs, and opens a window every time | `Task To Run` -- see `virtualenv_interpreter` |
| it ran, and declined to do anything | the job's own artifact, not here |

`Disabled` is the one state the scheduler cannot interpret on its own, because an
operator standing the tier down with `harness-switch.py --off jobs` leaves the task in
exactly the state the incident above did. `stood_down` reads the intent off that switch's
ledger; everything not written there is still the fault it was.

The last row is the one this deliberately does not cover: "ran fine, did nothing" is a
statement about the work, and the job that did it owns that log. This answers the prior
question -- *did it run at all* -- which no artifact can answer, because an artifact
that was never written and one whose job never ran are the same empty file.

What it does do is **hand the reader over**. Every job's artifact is named in
`ARTIFACTS`, so a failure line ends in `see logs/<file>` rather than in an exit code
with nowhere to go; the two halves answer different questions and the report is only
useful when it carries both.

Cadence is derived rather than configured: a healthy job's `Next Run Time` minus its
`Last Run Time` **is** its interval, whatever the trigger says, so nothing here has to
know that reconcile is every 15 minutes and the upgrade is daily. Adding a fourth job
needs no edit.

Windows-only by nature (`schtasks`), and silent everywhere else -- same contract as
`workspace-status.py`, which is what surfaces this: devkit's dashboard
(`devkit_dashboard.py`), on every read, and the daily `devkit-workspace-status` pass, which keeps a dashboard notice when there is something to say. It
used to say "at session start" here, and in five other files; nothing ever ran it there.

Tested in `tests/test_schedule_health.py`.
"""

from __future__ import annotations

import csv
import datetime as _dt
import io
import json
import re
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import devkit_schtasks
import harness_state
import machine_clock
import machine_jobs
import project_registry

# `ARTIFACTS` holds repo-relative paths, and the caller is `workspace-status.py`, whose
# cwd is the workspace rather than this checkout. Resolving against this file keeps the
# existence check answering "did the job write it", not "where was this run from".
REPO_ROOT = Path(__file__).resolve().parents[1]

# Every devkit job registers under this prefix, so the set maintains itself -- a job
# added tomorrow is checked without touching this file.
PREFIX = "devkit-"

# This module's one spawn has to be console-less, and for a reason that only arrived
# with a second caller. Session start runs it from a terminal, where a flashed console
# is invisible among the output; the scheduled passes and devkit's dashboard run it under
# `pythonw.exe` or a windowless gateway -- and Windows gives a brand new console window to
# every console child of a console-less parent. Without this each would open a black
# window every read, which is the exact regression `tests/test_scheduled_jobs.py`
# documents twice. Zero off Windows, where the flag does not exist.
NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# `schtasks` writes this when a task has never run. It is not a date to reason about.
NEVER = "N/A"

# A deliberate stand-down past `harness_state.STAND_DOWN_LIMIT`. Everything that varies
# (the date) comes after the ` -- `, so the finding `fix_loop.job_findings` files from
# the head is one signature however long the switch stays on.
STOOD_DOWN_TOO_LONG = ": stood down past the limit"
# A job that does nothing until a committed `projects.toml` setting names something, and
# that setting. While it is unset the README has each PC stand the job down, so that is
# the configuration and not a kill switch left on: 1842f46c asked for `devkit-rc-servers`
# back where nothing is served. Set again, a job still down is overdue like any other.
NEEDS_SETTING = {"devkit-rc-servers": "devkit.remoteControl"}
# `Schedule Type` values of a trigger that fires on an event rather than a clock. A task
# with no trigger at all is one too: only something asking starts it, so no scheduled fire
# of it was ever skipped. ff2fd380 filed `pathswitch`, which its tray starts and which was
# already up, as "its runs are overlapping".
EVENT_TRIGGERS = frozenset(
    {
        "At logon time",
        "At system start up",
        "On event",
        "When an event occurs",
        "At idle time",
        "On demand only",
    }
)

# The other spelling of "never ran", and the one that actually turned up: Windows fills
# both fields with sentinels rather than leaving them empty. `11/30/1999` is the epoch
# it uses for "no such time", and `0x00041303` is `SCHED_S_TASK_HAS_NOT_RUN`.
NEVER_RUN_DATE = _dt.date(1999, 11, 30)

# Codes in the `0x000413xx` range are *statuses*, not failures, and reading them as exit
# codes reports a healthy machine as broken. This was caught by running the check
# against the real scheduler: a task registered minutes earlier, due to fire that night,
# was reported as "last run failed (exit 267011)".
SCHED_S_TASK_HAS_NOT_RUN = 267011  # 0x00041303
SCHED_S_TASK_RUNNING = 267009  # 0x00041301
# How a run ended from outside reads: `/End`, a sign-out, the time limit. For a resident
# job -- every trigger an event, running until something stops it, as the retired
# `devkit-tray` did -- that is how every run ends, so it is no failure there (23f4ee82). A clocked
# job is ended that way by its own time limit, which is a hung run and stays one.
SCHED_S_TASK_TERMINATED = 267014  # 0x00041306
# The same end seen from the process: a sign-out or shutdown closes a resident job's
# console, and it exits `STATUS_CONTROL_C_EXIT` (host-scripts' D2R loggers, e530fb0a).
# Signed by `schtasks`, unsigned by `Get-ScheduledTaskInfo`, as below.
STATUS_CONTROL_C_EXIT = -1073741510  # 0xC000013A
STATUS_CONTROL_C_EXIT_UNSIGNED = 3221225786
# What PowerShell's `Stop-Process` leaves as the exit code of what it ended: a session
# stopped pathswitch's tray that way to see what a crash leaves behind (4388d792).
STOP_PROCESS_EXIT = -1
STOP_PROCESS_EXIT_UNSIGNED = 4294967295
RESIDENT_ENDS = frozenset(
    {
        SCHED_S_TASK_TERMINATED,
        STATUS_CONTROL_C_EXIT,
        STATUS_CONTROL_C_EXIT_UNSIGNED,
        STOP_PROCESS_EXIT,
        STOP_PROCESS_EXIT_UNSIGNED,
    }
)

# devkit's own resident jobs: installed with no time limit, so nothing of the scheduler's
# ends a run, and with a clock beside the logon trigger that only restarts one that died.
# They end from outside like any resident job: `devkit-dashboards`, stopped for a Windows
# reinstall, was filed as failed when the PC came back (e8599657).
RESIDENT_JOBS = frozenset({"devkit-dashboards", "devkit-notify"})

# `0x800710E0` -- documented as "the operator or administrator has refused the request",
# and what Task Scheduler reports when `MultipleInstancesPolicy` is `IgnoreNew` and a
# fire comes due while the previous run is still going. It is the *scheduler's* verdict
# on starting a second instance, never the job's exit code, so reading it as one calls a
# healthy mid-pass job broken -- which is how `devkit-worktree-reconcile` came to be
# reported as `last run failed (exit -2147020576)` on 2026-08-20 while its 09:00 pass was
# still running, 50 minutes into a job scheduled every 15.
#
# Both spellings are carried because the two Windows front ends disagree: `schtasks`
# signs the HRESULT and `Get-ScheduledTaskInfo` reports the same bits unsigned, so which
# one arrives here depends only on who was asked.
SCHED_REFUSED_ALREADY_RUNNING = -2147020576  # 0x800710E0, as `schtasks` signs it
SCHED_REFUSED_ALREADY_RUNNING_UNSIGNED = 2147946720  # the same bits, unsigned
OVERLAPPING = frozenset({SCHED_REFUSED_ALREADY_RUNNING, SCHED_REFUSED_ALREADY_RUNNING_UNSIGNED})

NOT_A_FAILURE = frozenset({0, SCHED_S_TASK_HAS_NOT_RUN, SCHED_S_TASK_RUNNING}) | OVERLAPPING

# A job that fires every two minutes outlives one fire whenever a ship takes its time, and
# the fire it skips loses nothing: the running one, or the next, ships what is there.
# Saying "its runs are overlapping" would file a finding over the schedule working.
# `devkit-medium-tier` is the same by design: a pass works through every project origin
# moved past, for up to `tier-pass.DEFAULT_PASS_MINUTES`, on a 15-minute cadence, and the
# next pass reads every tip again (74329698 filed its 12:15 skip as a defect).
# `devkit-fix-trigger` is the ship task's shape again, and `devkit-local-e2e` the medium
# tier's: a run lasts up to an hour a project on a half-hourly cadence.
# `devkit-dashboards` is resident with a 15-minute repetition that exists only to restart
# a gateway that died (`install-dashboards.py`), so every refused fire is it running.
# `devkit-notify` is the same shape for the alert listener (`install-notify.py`).
# `devkit-after-merge` drains every queue on a five-minute cadence, and a drain that runs
# a task outlives a fire: one run in 231 did, 418 s from 22:45 on 2026-11-30, and was filed
# as overlapping (85b5acb7). Every task is a claim ref the next fire reads again.
# `devkit-collectors` redeploys a collector whose checkout moved, and an image built from
# nothing outlives its 15 minutes: 21 minutes for ibkr_trader's on 2026-12-15 (5f801ff5),
# the seventh overlap filed and the only one left that `started_on_demand` cannot excuse.
# A pass that hangs says so itself: it fails on its own bounds, or its time limit ends it.
# `devkit-elevated` looks for a request every five minutes, and upgrading a PC's apps is
# one request that takes an hour (d87e993f); whatever is left in the spool waits for it.
# `devkit-machine-apps` looks again every `install-machine-apps.RETRY_MINUTES` for an idle
# moment, and its pass may run to `TIME_LIMIT` waiting on that worker -- 53 minutes on an
# upgrade day (2026-12-16) -- so each retry inside it is refused (d11693af). Its 05:00
# retry also meets the 05:00 daily fire every day, and one of the two is skipped
# (69555eed). The running pass does what the refused fire would, and the next fire asks
# `machine-apps.due` anew.
# `devkit-fix-pass` is started by `fix_trigger.py` at any minute something turns red, so
# the half-hourly fire often finds that run going: 11:26 met by 11:30 on 2026-12-28, read
# as overlapping by the fleet audit and the dashboard on both PCs, where only the pass
# excused itself (c4192c14). A pass that hangs is the watchdog's `pass-hung`, at
# `fix-pass-watchdog.TIMEOUT`, and one hung outside it, ended at the task's time limit, is
# filed by the next run (`fix-pass-watchdog.file_lost_runs`): the task's Last Result for it
# is often overwritten in the same second.
OVERLAP_EXPECTED = frozenset(
    {
        "devkit-after-merge",
        "devkit-collectors",
        "devkit-elevated",
        "devkit-fix-pass",
        "devkit-machine-apps",
        "devkit-ship",
        "devkit-medium-tier",
        "devkit-dashboards",
        "devkit-notify",
        "devkit-fix-trigger",
        "devkit-local-e2e",
    }
)

# A fire skipped this soon after the machine came up is its catch-up working: every fire
# slept or shut through starts at once (`StartWhenAvailable`, `machine_clock`), and the
# next clock fire finds that run still going. 061e40de, 889ae996 and f6ce3419 were one
# boot, at 17:48 on 2026-11-21 after an unexpected shutdown, filed as three overlapping
# jobs at 18:00 -- and the same three had been retired once already as "one skip at
# boot". An hour is every job's `ExecutionTimeLimit`, so no catch-up run outlives it.
CATCH_UP = _dt.timedelta(hours=1)


def catching_up(job: Job, awake: _dt.datetime | None) -> bool:
    """Whether `job`'s skipped fire came within `CATCH_UP` of the machine booting or
    waking at `awake`, in the scheduler's naive local time; None, or a fire before it,
    is not."""
    if awake is None or job.last_run is None:
        return False
    return _dt.timedelta(0) <= job.last_run - awake <= CATCH_UP


# A job something else also starts by hand keeps a per-run history, read to tell an
# overrun from a collision. `fix_trigger.FOLLOWERS` runs `devkit-worktree-reconcile` with
# `schtasks /Run` every time `green` moves, so a clock fire minutes later finds that run
# still going: 797a6aff was the 22:14 follower run (165 s, on a 15-minute cadence) met by
# the 22:15 fire, filed as "its runs are overlapping".
HISTORY: dict[str, str] = {
    "devkit-worktree-reconcile": "logs/reconcile.history.jsonl",
}
# How many of the last runs are searched for the one the skipped fire met.
HISTORY_TAIL = 50
# A job run under `log-wrap.py` (`devkit_schtasks.logged`) has a per-run history already:
# the wrapper's `job-runs.jsonl`, every wrapped job's runs in one file, each row naming
# its task by the installer's `LABEL` and saying how long it took. `devkit-collectors` is
# the other `FOLLOWER`, so its 17:28 follower run met the 17:30 fire and was filed as
# "its runs are overlapping" (9a50bc95). `tests/test_schedule_health.py` holds every
# follower to a history here or in `HISTORY`, and each label to its installer's.
WRAPPED_RUNS = "logs/job-runs.jsonl"
WRAPPED: dict[str, str] = {
    "devkit-collectors": "Scheduled: Collectors",
}
# The shared file interleaves every wrapped job, so a run is searched for further back.
WRAPPED_TAIL = 1000


def run_spans(
    text: str, label: str = "", tail: int = HISTORY_TAIL
) -> list[tuple[_dt.datetime, _dt.datetime]]:
    """Each run's `(started, ended)` in a history's last `tail` lines, newest first. With
    `label`, the lines are `WRAPPED_RUNS` rows: only that task's, ended `seconds` after
    they started. A row that will not read, or carries no UTC offset, is passed over."""
    spans = []
    for line in reversed(text.splitlines()[-tail:]):
        try:
            row = json.loads(line)
            if label and row.get("task") != label:
                continue
            started = _dt.datetime.fromisoformat(row["started"])
            if label:
                ended = started + _dt.timedelta(seconds=float(row["seconds"]))
            else:
                ended = _dt.datetime.fromisoformat(row["ended"])
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        if started.tzinfo is not None and ended.tzinfo is not None:
            spans.append((started, ended))
    return spans


def started_on_demand(
    job: Job, root: Path | None = None, history: dict[str, str] | None = None
) -> bool:
    """Whether the run `job`'s skipped fire met started less than one interval before it.

    The clock cannot have started that run -- its last fire was a whole interval earlier
    -- so something started it on demand, and the fire skipped what that run was doing.
    An overrun is a run that began at a clock fire and outlived the next one, which this
    never excuses. No history, or no interval, reads as False; `met_on_demand` judges
    the runs a history holds.
    """
    path = (HISTORY if history is None else history).get(job.name, "")
    label = "" if path else WRAPPED.get(job.name, "")
    path = path or (WRAPPED_RUNS if label else "")
    interval = job.interval
    if not path or job.last_run is None or interval is None:
        return False
    skipped = job.last_run.astimezone()  # the scheduler's naive local time, made aware
    try:
        text = ((REPO_ROOT if root is None else root) / path).read_text(encoding="utf-8")
    except OSError:
        return False
    spans = run_spans(text, label, WRAPPED_TAIL if label else HISTORY_TAIL)
    return met_on_demand(spans, skipped, interval)


def met_on_demand(
    spans: list[tuple[_dt.datetime, _dt.datetime]],
    skipped: _dt.datetime,
    interval: _dt.timedelta,
) -> bool:
    """Whether the run a fire at `skipped` met began less than `interval` before it.

    A run spanning the fire answers by its own start. But a history row is written when
    its run *ends*, so the run the fire met is often not in it yet: fdc412d5 was the
    04:58 follower run, judged at 05:00 while still going. One instance runs at a time,
    so a recorded run that ended less than one interval before the fire puts the start
    of the one still going later still: a start the clock cannot have made either.
    Neither is the overrun case, and reads as False.
    """
    for started, ended in spans:
        if started <= skipped <= ended:
            return skipped - started < interval
    ends = [ended for _, ended in spans if ended <= skipped]
    return bool(ends) and skipped - max(ends) < interval


def awake_local(now: float | None = None) -> _dt.datetime | None:
    """`machine_clock.awake_since` as the scheduler's naive local time, or None."""
    since = machine_clock.awake_since(now)
    return None if since is None else _dt.datetime.fromtimestamp(since)


# How many intervals a job may miss before it is worth a line. One is noise: a laptop
# asleep at 04:00 misses a daily run and catches it the next night, which is the system
# working. Two consecutive misses is a job that has stopped.
STALE_INTERVALS = 2.0

# Where each job's own account of its last run lives, relative to the devkit checkout.
#
# **The exit code alone is a dead end.** "devkit-docker-prune: last run failed (exit 1)"
# is a true and complete sentence that tells a fresh agent nothing it can act on: the
# job runs windowless, so there is no terminal it scrolled off, and until this table
# existed the reader's only remaining move was to guess. One `see <path>` closes that,
# and it costs nothing at session start because the line is only printed when something
# is already wrong.
#
# Hand-maintained on purpose -- there is no rule mapping a task name to a file, since
# each job chose its own artifact for its own reasons. `tests/test_scheduled_jobs.py`
# requires an entry here for every job devkit knows how to install, so the drift this
# invites is caught in the suite rather than by the next person to read a bare exit code.
ARTIFACTS: dict[str, str] = {
    "devkit-worktree-reconcile": "logs/reconcile.log",
    "devkit-release": "logs/scheduled-devkit-release.log",
    "devkit-upgrade-projects": "logs/upgrade.log",
    "devkit-docker-prune": "logs/scheduled-docker-prune.log",
    "devkit-docker-stop-idle": "logs/scheduled-docker-stop-idle.log",
    "devkit-global-tools": "logs/global-tools.log",
    "devkit-machine-apps": "logs/machine-apps.log",
    "devkit-rc-servers": "logs/rc-servers.log",
    "devkit-reap-stale": "logs/reap-stale.log",
    "devkit-workspace-status": "logs/scheduled-workspace-status.log",
    "devkit-installers": "logs/installers.log",
    "devkit-fix-pass": "logs/fix-pass.log",
    "devkit-fix-trigger": "logs/scheduled-fix-trigger.log",
    "devkit-ship": "logs/ship-pass.log",
    "devkit-collectors": "logs/collectors.log",
    "devkit-dashboards": "logs/dashboards.log",
    "devkit-notify": "logs/notify-listen.log",
    "devkit-local-e2e": "logs/scheduled-local-e2e.log",
    "devkit-medium-tier": "logs/scheduled-medium-tier.log",
    "devkit-after-merge": "logs/scheduled-after-merge.log",
    "devkit-resources": "logs/scheduled-resources.log",
    "devkit-secrets": "logs/scheduled-secrets.log",  # pragma: allowlist secret - a log's path
    # Absolute, the one job here that may not write in a checkout (`elevated_worker.py`).
    "devkit-elevated": "C:/ProgramData/devkit/elevated/worker.log",
}


# A job that keeps the step its run is in *now*, beside a per-run artifact it writes only
# once the run ends (`reconcile_journal.RUNNING`). When that artifact is an earlier run's,
# this is the one file that says where the run in question was: 1f44005c's sweep had
# "an earlier run's account" and nothing else to read about the 00:30 pass.
IN_FLIGHT: dict[str, str] = {
    "devkit-worktree-reconcile": "logs/reconcile.running.json",
}


def in_flight_hint(name: str, root: Path, in_flight: dict[str, str] | None = None) -> str:
    """`"; see <marker> ..."` when `name` keeps an in-flight marker and one is on disk."""
    path = (IN_FLIGHT if in_flight is None else in_flight).get(name, "")
    if not path or not (root / path).is_file():
        return ""
    return f"; see {path} for the step a pass still running, or one that died, was last in"


def failure_artifact(
    name: str,
    artifacts: dict[str, str] | None = None,
    root: Path | None = None,
    since: _dt.datetime | None = None,
) -> str:
    """The artifact to cite for `name`'s run at `since`: its `.failed` copy when that run
    wrote one, else the per-run artifact ("" for a job with none).

    The per-run artifact belongs to whichever pass ran last, and a job that fails once and
    passes fifteen minutes later has erased the only account of the failure before any
    sweep reads it -- 3a8c74a3 was `devkit-worktree-reconcile` failing at 22:30, filed
    pointing at `logs/reconcile.log`, and read beside the next pass's `exit=0`. `log-wrap.py`
    and `worktree.write_reconcile_log` keep `<stem>.failed.log` for exactly this, written
    only on a failure; a copy older than `since` is an earlier failure's, not this one's.
    """
    path = (ARTIFACTS if artifacts is None else artifacts).get(name, "")
    if not path.endswith(".log"):
        return path
    kept = path[: -len(".log")] + ".failed.log"
    target = (REPO_ROOT if root is None else root) / kept
    try:
        written = _dt.datetime.fromtimestamp(target.stat().st_mtime)
    except OSError:
        return path
    return kept if since is None or written >= since else path


def run_artifact(
    name: str,
    artifacts: dict[str, str] | None = None,
    root: Path | None = None,
    since: _dt.datetime | None = None,
) -> str:
    """`failure_artifact`'s choice when the file there is the account of the run at
    `since` -- present, not empty, and written no earlier than it -- else "".

    What a finding may cite as evidence: `artifact_hint` tells a reader in words that a
    file is missing, empty or an earlier run's, but a ledger `evidence=` is read as the
    run's own account by whoever triages it.
    """
    path = failure_artifact(name, artifacts, root, since)
    if not path:
        return ""
    try:
        stat = ((REPO_ROOT if root is None else root) / path).stat()
    except OSError:
        return ""
    written = _dt.datetime.fromtimestamp(stat.st_mtime)
    return path if stat.st_size and (since is None or written >= since) else ""


def artifact_hint(
    name: str,
    artifacts: dict[str, str] | None = None,
    root: Path | None = None,
    since: _dt.datetime | None = None,
) -> str:
    """`" -- see logs/x.log"` for a job that kept one, and the truth when it did not.

    A job with no entry gets no pointer rather than a guessed path: sending a reader to
    a file that was never written is worse than sending them nowhere, because an absent
    artifact reads as "the job never ran" and that is a different diagnosis.

    **An entry whose file is not there is that same dead end**, which the paragraph above
    asserted and the code did not check. `devkit-docker-prune` produced exactly it: the
    job failed at 11:58 under the hand-registered command, the corrected task -- the one
    that wraps the run in `log-wrap.py --always` -- was registered at 16:18 the same day,
    and Windows carries a task's `Last Result` across the `/Create /F` that replaces it.
    So the scheduler went on reporting a failure from a command that no longer existed,
    and every session start sent its reader to a file that *could not* exist, because the
    run it describes predates the wrapper that would have written one.

    Naming the absence costs one `stat` and turns that into the two things it can mean:
    the failing run predates the artifact, or the job died before writing it. Both point
    at the same next move -- compare the registered command against its installer, which
    `install-<job>.py --status` prints and `--yes` makes true again idempotently.

    **An artifact that is present but empty is the third spelling of that dead end**, and
    the one this reported as `see logs/upgrade.log` for months. `upgrade-project.py` --
    and every other job whose artifact is a *failure* artifact -- writes an empty file on
    a clean run deliberately, so a fixed failure cannot go on sending readers after
    itself. That makes a zero-byte artifact the strongest evidence available that the
    scheduler's verdict is history: `devkit-upgrade-projects` was found reporting exit 2
    from 08:51 beside an artifact a clean 19:36 run had emptied, and reading the file
    answered neither question -- no error, and no success either, which is exactly how it
    was reported.

    So `since` (the failed run's own timestamp) turns the mtime into the answer. Newer
    means a later run finished clean and the scheduler is simply repeating its last
    *scheduled* result, which a hand-run pass never updates. Not newer -- or unknown --
    means the run itself recorded nothing, and the job's own console output is the only
    remaining place to look.

    The pointer names `failure_artifact`'s choice, so a run that kept a `.failed` copy is
    read from that rather than from the pass that overwrote it.

    **A full artifact written before `since` is an earlier run's**, and `see` would send
    the reader to it as this run's account. 631737a8 was that: social-scraper's 13:30
    fire was skipped because the 13:00 run was still going, and two minutes later the
    pointer named the log the 12:30 run had left -- the 13:00 run writes only once it
    ends, which is after the fire it overlapped.
    """
    path = failure_artifact(name, artifacts, root, since)
    if not path:
        return ""
    base = REPO_ROOT if root is None else root
    target = base / path
    try:
        size = target.stat().st_size
        written = _dt.datetime.fromtimestamp(target.stat().st_mtime)
    except OSError:
        return f" -- no {path}: the run predates it, or died before writing one"
    if size and (since is None or written >= since):
        return f" -- see {path}"
    if size:
        return (
            f" -- {path} was last written {written:%Y-%m-%d %H:%M}, before this run: an "
            f"earlier run's account, so this one had not finished or died before writing"
        ) + in_flight_hint(name, base)
    if since is not None and written > since:
        return (
            f" -- {path} is empty and was rewritten {written:%Y-%m-%d %H:%M}, after this "
            f"run: a later pass finished clean and the scheduler is reporting history"
        )
    return f" -- {path} is empty: this run recorded nothing, so it left no diagnosis"


@dataclass(frozen=True)
class Job:
    """One scheduled task, as the scheduler describes it."""

    name: str
    enabled: bool
    last_result: int
    last_run: _dt.datetime | None = None
    next_run: _dt.datetime | None = None
    command: str = ""
    # Every trigger is an event (logon, boot), none a clock: no next run time ever, so a
    # first run not yet made is the event not yet happened, not a run missed.
    event_only: bool = False
    # The scheduler's `Status` column as written (`Running`, `Ready`), or "" when the
    # query did not carry it. devkit's dashboard shows it (`devkit_dashboard.job_view`).
    status: str = ""

    @property
    def interpreter(self) -> str:
        """The executable out of the whole registered command line, or `""`.

        `Task To Run` is `<Command>` and `<Arguments>` joined back together with a space,
        and `schtasks` leaves the command unquoted however the arguments are quoted -- so
        the first whitespace token is wrong for any path containing a space, which every
        one of these does on a machine whose profile name is two words. Everything up to
        the first `.exe` is right for both, and `schtasks` truncates the tail of a long
        command line, which is another reason not to depend on anything but the head.
        """
        text = self.command.strip().lstrip('"')
        match = re.match(r"(?i)(.*?\.exe)", text)
        if match:
            return match.group(1)
        return text.split(" ", 1)[0]

    @property
    def interval(self) -> _dt.timedelta | None:
        """This job's own cadence, or None when it cannot be derived.

        `next_run - last_run` for a job that has run and is still scheduled. A disabled
        job has no next run, and a job that has never run has no last one -- both are
        already reported by a rule above, so returning None here costs nothing.
        """
        if self.last_run is None or self.next_run is None:
            return None
        gap = self.next_run - self.last_run
        return gap if gap > _dt.timedelta(0) else None


def parse_time(raw: str) -> _dt.datetime | None:
    """`schtasks`' local-time stamp, or None for `N/A` and anything unparseable.

    Several formats reach this depending on locale, so it tries the common ones and
    gives up quietly rather than raising: a status line that can crash a session start
    is a status line that gets deleted.

    **The date and the clock vary independently**, which is the trap: `schtasks` builds
    a stamp from the machine's short-date setting and its long-time setting, and neither
    constrains the other. So an ISO short date beside a 12-hour clock --
    `2026-09-02 9:02:42 AM` -- is an ordinary machine, and it was not covered here. Every
    stamp on it parsed as None, and a job with neither a last run nor a next run is
    indistinguishable from one that has never run: four healthy jobs were reported as
    never having run at every session start, which is this module's own failure mode
    turned inside out. Cover the product of the two, not the spellings seen so far.
    """
    text = raw.strip()
    if not text or text.startswith(NEVER):
        return None
    for fmt in (
        "%m/%d/%Y %I:%M:%S %p",
        "%m/%d/%Y %H:%M:%S",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %I:%M:%S %p",
    ):
        try:
            parsed = _dt.datetime.strptime(text, fmt)
        except ValueError:
            continue
        return None if parsed.date() == NEVER_RUN_DATE else parsed
    return None


def parse_tasks(stdout: str, prefix: str = PREFIX, also: frozenset[str] = frozenset()) -> list[Job]:
    """Every `prefix` job in `schtasks /Query /FO CSV /V` output, plus any named in `also`.

    `also` is how devkit's dashboard asks about the scheduled collectors in the same query: they
    are named after their project, not `devkit-`, because they are not devkit's jobs --
    which is also why `report`, and the fix pass behind it, never pass it.

    The header repeats between tasks in some Windows builds, so rows whose values equal
    the column names are dropped -- without that, one phantom job per task appears with
    a `Last Result` of `"Last Result"` and the whole report becomes noise.

    **`schtasks` emits one row per *trigger*, not per task**, so a task with more than
    one appears more than once. That was theoretical until `devkit-rc-servers` gained a
    boot trigger beside its repetition, and then it was not: the tray listed the job
    twice and `problems` would have reported any fault with it twice.

    The rows are merged rather than deduplicated by taking the first, because they
    disagree about exactly one field that matters. Every trigger reports the same last
    run and the same result, but its own **next** run -- and `Job.interval` is
    `next_run - last_run`, so keeping a boot trigger's row (which has no next run at all
    until the next boot) would either lose the cadence or invent a wrong one. The
    earliest next run is both the true answer to "when does this fire next" and the one
    that yields the real interval.
    """
    merged: dict[str, Job] = {}
    for row in csv.DictReader(io.StringIO(stdout)):
        name = (row.get("TaskName") or "").lstrip("\\")
        if not (name.startswith(prefix) or name in also) or name == "TaskName":
            continue
        raw_result = (row.get("Last Result") or "").strip()
        try:
            result = int(raw_result)
        except ValueError:
            continue
        job = Job(
            name=name,
            enabled=(row.get("Scheduled Task State") or "").strip().lower() == "enabled",
            last_result=result,
            last_run=parse_time(row.get("Last Run Time") or ""),
            next_run=parse_time(row.get("Next Run Time") or ""),
            command=(row.get("Task To Run") or "").strip(),
            event_only=(row.get("Schedule Type") or "").strip() in EVENT_TRIGGERS,
            status=(row.get("Status") or "").strip(),
        )
        seen = merged.get(name)
        merged[name] = job if seen is None else merge_triggers(seen, job)
    return list(merged.values())


def merge_triggers(seen: Job, row: Job) -> Job:
    """One task's rows, one per trigger, as one job: the earliest next run (see
    `parse_tasks`), and event-only only when every trigger is an event."""
    seen = replace(seen, event_only=seen.event_only and row.event_only)
    if row.next_run is not None and (seen.next_run is None or row.next_run < seen.next_run):
        seen = replace(seen, next_run=row.next_run)
    return seen


def virtualenv_interpreter(job: Job) -> Path | None:
    """The base install behind a job registered against a venv interpreter, else None.

    **This is the one check here that reads the registration rather than the run**, and
    it exists because the failure it catches is invisible to every other row of this
    module's table: the job fires, exits 0, writes its artifact, and puts a console
    window on the desktop anyway.

    `pythonw.exe` inside a virtualenv is not an interpreter. It is a stub deferring to the
    base install named in `pyvenv.cfg`, and **uv builds that stub as a trampoline that
    spawns the base as a child process**. A scheduled task running it is correctly
    console-less, so Windows hands its console-*less* child a brand new visible one --
    which is how `devkit-global-tools`, the only job whose interpreter came from a
    `.venv`, went on flashing a window through two rounds of fixing exactly this bug.
    Both rounds were reported by a human watching windows flash, because every guard was
    a source-level scan of devkit's own files and no scan can tell that a file *named*
    `pythonw.exe` is a trampoline rather than an interpreter. This one asks the machine.

    A venv `<Command>` is worth a line even where the stub is CPython's in-process copy:
    `install-global-tools.interpreter` prefers a checkout's `.venv`, and a box's `.venv`
    is deleted the moment its PR merges, taking the task's command with it.

    None for a job with no command recorded, so a scheduler front end that stops
    reporting one degrades to silence rather than to a false alarm.
    """
    executable = job.interpreter
    if not executable:
        return None
    return devkit_schtasks.venv_home(executable)


def stood_down(path: Path | None = None) -> frozenset[str]:
    """The jobs switched off **on purpose**: by `harness-switch.py`, or by this PC's own
    `devkit.jobs` (`machine_jobs.py`).

    `--off jobs` disables the branch-delivery tasks with `schtasks /Change /DISABLE` and
    records the group in `harness_state`'s ledger. From the scheduler's side that is
    byte-for-byte the accident this module exists to catch -- `Scheduled Task State` says
    `Disabled` either way -- so the scheduler alone cannot tell the two apart, and
    reporting both as faults is what makes the real one skippable.

    **The ledger is the only place the intent is written down**, which is what makes it
    the right thing to consult rather than a suppression list of this module's own: it is
    already the record `--status` prints and `--on` restores from, so a job stops being
    reported exactly when someone stood it down and starts again the moment they put it
    back. A hand-disabled job is in no ledger and is still a fault -- which is the whole
    of the 471-missed-runs incident in the header, and stays reported.

    An alias, kept because this module's readers ask the scheduler's question and should
    not have to know which module owns the switch. `harness_state` owns the ledger, so it
    owns what the ledger means; reading the file a second way here is how the two answers
    would eventually disagree.
    """
    return harness_state.stood_down(path)


def without_setting(root: Path = REPO_ROOT) -> frozenset[str]:
    """The jobs of `NEEDS_SETTING` whose setting `root`'s `projects.toml` leaves unset, and
    those this PC leaves off by choice (`machine_jobs.off_here`).

    None of the first when the registry cannot be read: an unknown excuses no stand-down."""
    off = machine_jobs.off_here(root)
    try:
        return off | frozenset(
            name
            for name, key in NEEDS_SETTING.items()
            if not project_registry.setting(key, repo_root=root)
        )
    except (OSError, ValueError):
        return off


def stood_down_overdue(
    now: _dt.datetime, path: Path | None = None, root: Path = REPO_ROOT
) -> dict[str, _dt.datetime]:
    """The jobs of `stood_down` left down past the limit (`harness_state.overdue`), bar
    those with nothing to do (`without_setting`), whose stand-down is the configuration."""
    idle = without_setting(root)
    late = harness_state.overdue(now, path)
    return {name: since for name, since in late.items() if name not in idle}


def overdue_stand_downs(jobs: list[Job], overdue: Mapping[str, _dt.datetime]) -> list[str]:
    """A line for each job still disabled that `overdue` says has been stood down too long.

    The lines `problems` leaves out for a deliberate stand-down, once the stand-down has
    outlived `harness_state.STAND_DOWN_LIMIT`; a caller adds them to `problems`' own. A
    job running again is `problems`' to judge, whatever the ledger says."""
    return [
        f"{job.name}{STOOD_DOWN_TOO_LONG} -- since {overdue[job.name]:%Y-%m-%d}, by "
        f"harness-switch.py; a kill switch left on: put it back with "
        f"`python scripts/harness-switch.py --on --job {job.name}`"
        for job in sorted(jobs, key=lambda item: item.name)
        if not job.enabled and job.name in overdue
    ]


def problems(
    jobs: list[Job],
    now: _dt.datetime | None = None,
    deliberate: frozenset[str] = frozenset(),
    root: Path | None = None,
    artifacts: dict[str, str] | None = None,
    awake: _dt.datetime | None = None,
) -> list[str]:
    """One line per job that needs attention; [] when they are all healthy.

    Ordered so the most actionable comes first, and **at most one line per job** -- a
    disabled job is also stale and also has a stale result, and reporting all three
    would bury the one fact that explains the other two.

    The registration check goes last for that reason and not because it matters least: a
    misregistered command is permanent, so it is still there to report next session,
    while a failing run is the thing that may not be.

    `root` is the checkout whose `logs/` the jobs write, `REPO_ROOT` when None. A pass
    run from a tree cut off that checkout passes it: 104d356c was filed from a
    supervisor's tree as "no logs/reconcile.log" beside evidence naming the checkout's
    own kept copy, because the hint stat'ed the tree's empty `logs/`.

    `artifacts` replaces `ARTIFACTS` for the pointers, for a caller judging jobs that
    table does not list -- the dashboard's scheduled collectors.

    `awake`, when the machine last booted or woke in the scheduler's local time
    (`awake_local`), excuses an overlap that is its catch-up (`catching_up`).
    """
    moment = now or _dt.datetime.now()
    found = (
        None
        if job.last_result in OVERLAPPING
        and (catching_up(job, awake) or started_on_demand(job, root))
        else job_problem(job, moment, deliberate, root, artifacts)
        for job in sorted(jobs, key=lambda item: item.name)
    )
    return [line for line in found if line is not None]


def overlaps(job: Job) -> bool:
    """Whether `job`'s last fire was skipped for a run still going, and that is news.

    Not for `OVERLAP_EXPECTED`, nor for a resident job -- every trigger an event -- which
    runs until something ends it, so a second start refused is the one running working,
    as the retired `devkit-tray`'s was: data-lake's pool restarts on a called-off shutdown, which
    mostly finds it still up (68357ee3).
    """
    return (
        job.last_result in OVERLAPPING and job.name not in OVERLAP_EXPECTED and not job.event_only
    )


def job_problem(
    job: Job,
    moment: _dt.datetime,
    deliberate: frozenset[str],
    root: Path | None,
    artifacts: dict[str, str] | None,
) -> str | None:
    """`problems`' line for one job, in its order of precedence; None when it is healthy."""
    if not job.enabled:
        if job.name in deliberate:
            # Stood down through `harness-switch.py --off jobs`, which wrote the
            # name to the ledger `deliberate` came from. A state someone chose is
            # not a fault, and `--status` is where it is reported; saying it again
            # here as a problem is what trains a reader to skim this whole block --
            # until it outlives the limit, which `overdue_stand_downs` reports.
            return None
        return f"{job.name}: disabled -- nothing is running it"
    if job.last_run is None:
        # A job registered an hour ago and due tonight has never run and is
        # perfectly healthy. Only a *missed* first run is worth a line, and the
        # scheduler says which that is: its next run is already in the past.
        if job.event_only:
            return None  # it fires on its event, which has not come round yet
        if job.next_run is None or job.next_run < moment:
            return f"{job.name}: registered but has never run"
        return None
    if overlaps(job):
        # Not a failure, but not silence either: a job whose pass outlives its own
        # interval is running essentially continuously, and that background cost is
        # invisible everywhere else.
        return (
            f"{job.name}: a run was still going at "
            f"{job.last_run:%Y-%m-%d %H:%M}, so the scheduled fire was skipped -- "
            f"its runs are overlapping"
            f"{artifact_hint(job.name, artifacts, root=root, since=job.last_run)}"
        )
    resident = job.event_only or job.name in RESIDENT_JOBS
    resident_stop = resident and job.last_result in RESIDENT_ENDS
    if job.last_result not in NOT_A_FAILURE and not resident_stop:
        return (
            f"{job.name}: last run failed (exit {job.last_result}) at "
            f"{job.last_run:%Y-%m-%d %H:%M}"
            f"{artifact_hint(job.name, artifacts, root=root, since=job.last_run)}"
        )
    interval = job.interval
    if interval and moment - job.last_run > interval * STALE_INTERVALS:
        missed = (moment - job.last_run) / interval
        return (
            f"{job.name}: has not run since {job.last_run:%Y-%m-%d %H:%M} "
            f"({missed:.0f} intervals ago)"
        )
    base = virtualenv_interpreter(job)
    if base is None:
        return None
    return (
        f"{job.name}: runs {job.interpreter}, a virtualenv stub that defers to "
        f"{base} -- under uv it spawns that as a child, and Windows gives the "
        f"child of a console-less task a visible console. Re-run the job's "
        f"installer with --yes to re-register it against the base interpreter"
    )


def query(prefix: str = PREFIX, also: frozenset[str] = frozenset()) -> list[Job]:
    """Ask the scheduler. [] on any failure, including not being Windows at all."""
    stdout = scheduler_csv()
    return [] if stdout is None else parse_tasks(stdout, prefix, also)


def scheduler_csv() -> str | None:
    """`schtasks /Query /FO CSV /V`'s output; None on any failure, or off Windows."""
    try:
        result = subprocess.run(
            ["schtasks", "/Query", "/FO", "CSV", "/V"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def report(prefix: str = PREFIX, now: _dt.datetime | None = None) -> list[str]:
    """The lines a caller should print. Empty means every scheduled job is healthy.

    "Healthy" includes a job deliberately stood down: `problems` is pure and takes the
    intent as an argument, and this reads it off the machine, with when it last came up:
    without that, a snapshot minutes after a boot called the catch-up runs overlapping.
    """
    jobs = query(prefix)
    late = stood_down_overdue(_dt.datetime.now(_dt.UTC))
    found = problems(jobs, now, stood_down(), awake=awake_local())
    return found + overdue_stand_downs(jobs, late)
