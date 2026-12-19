#!/usr/bin/env python3
"""Register the nightly `machine-apps.py --yes` pass as a Windows Scheduled Task.

The third of the nightly movers: `install-upgrade-schedule.py` moves devkit into each
project, `install-global-tools.py` the global npm tools and the agent CLIs, and this the
apps under both -- Docker Desktop, WSL, Git, the GitHub CLI, Node, uv. `machine-apps.py`'s
docstring has the argument, and `elevated_worker.py` the half that runs as an
administrator, which this job only asks for and never registers.

05:00, after the 04:30 global-tools pass and the 04:45 remote-control update
(`rc_config`), and an hour and a half after `devkit-docker-stop-idle`, so most nights
Docker's stacks are already down when this asks to stop it.

**And every `RETRY_MINUTES` all day**, one repeating trigger from 05:00 (never a daily
trigger beside it, or the two fire together and the scheduler refuses one). A PC shut down at night runs the 05:00 fire when
it boots, with someone at it, so Docker was held every day there (2026-12-15 to -18 on
the owner's desk, 4.98.0 under 4.103.0). Each fire is cheap: `--when-due`
(`machine-apps.due`) reads the artifact and the idle clock and exits before any winget
call unless the day's pass has not run, or it held Docker for someone who has since been
away `IDLE_FOR`. `RETRY_MINUTES` is under `IDLE_FOR` so a half-hour away is caught.

`TIME_LIMIT` is above `machine-apps.WAIT_FOR`, the wait for the worker, plus a Docker
stop and start, both listings, uv's Pythons and the per-user stage (`USER_BUDGET` and its
last step, which a slow download may take to `elevated_worker.UPGRADE_TIMEOUT`):
a run killed while it waits would leave Docker stopped.

Read-only by default -- `--check`, `--yes` and the bare plan, as its siblings. Windows-only
by nature; elsewhere it prints the crontab line and changes nothing. Installers are not in
`sync-devkit.py`'s `MANIFEST`: this configures *this* machine.

The builders are pure and tested in `tests/test_install_machine_apps.py`.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import devkit_schtasks
import harness_state
import installer_cli
import sweep

REPO_ROOT = Path(__file__).resolve().parents[1]

# Stable: renaming it orphans whatever a previous version registered.
TASK_NAME = "devkit-machine-apps"
# Machine maintenance: standing the agent tier down leaves this running.
GROUP = "maintenance"
DEFAULT_TIME = "05:00"
# How often the pass looks again for a moment to do what the day's pass held for someone.
RETRY_MINUTES = 15
TIME_LIMIT = "PT240M"
# `machine-apps.ARTIFACT`, checked against it and `schedule_health.ARTIFACTS` by
# `tests/test_scheduled_jobs.py`.
ARTIFACT = "logs/machine-apps.log"
# The `log-wrap.py --always` label, which files each failed run on the ledger.
LABEL = "Scheduled: Machine Apps"
BOXES_DIR = sweep.BOXES_DIR_NAME
WINDOWS = os.name == "nt"

Runner = devkit_schtasks.Runner


def run_command(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    """`devkit_schtasks.Runner` shape: a spawn failure is a returncode, not a traceback."""
    try:
        return subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError as exc:
        return subprocess.CompletedProcess(list(argv), 1, "", str(exc))


def runner_script(root: Path = REPO_ROOT) -> Path:
    return root / "scripts" / "machine-apps.py"


def interpreter(root: Path = REPO_ROOT) -> str:
    """The interpreter of `root`, never a box's: a box's `.venv` is deleted when its PR
    merges, and the task would go on naming it (`install-global-tools.interpreter`)."""
    venv = (
        root / ".venv" / ("Scripts" if WINDOWS else "bin") / ("python.exe" if WINDOWS else "python")
    )
    if venv.is_file():
        return str(venv)
    if BOXES_DIR in Path(sys.executable).parts:
        return getattr(sys, "_base_executable", "") or sys.executable
    return sys.executable


# The interpreter for the task's own `<Command>`, by the name
# `tests/test_scheduled_jobs.py` finds every job's resolver under:
# `devkit_schtasks.windowless` owns why a `.venv`'s `pythonw.exe` is not the answer.
windowless = devkit_schtasks.windowless


@dataclass(frozen=True)
class Schedule:
    name: str
    python: str
    script: str
    at: str

    @property
    def command(self) -> list[str]:
        """`--yes` is the whole point: without it the pass reports and upgrades nothing.
        `--when-due` makes the `RETRY_MINUTES` fires cheap (`machine-apps.due`)."""
        return [self.python, self.script, "--yes", "--when-due"]


def schedule_for(at: str = DEFAULT_TIME, root: Path = REPO_ROOT) -> Schedule:
    return Schedule(
        name=TASK_NAME,
        python=windowless(interpreter(root)),
        script=str(runner_script(root).resolve()),
        at=at,
    )


def valid_time(at: str) -> bool:
    """`HH:MM`, 24-hour."""
    hours, _, minutes = at.partition(":")
    if not (hours.isdigit() and minutes.isdigit()) or len(hours) != 2 or len(minutes) != 2:
        return False
    return 0 <= int(hours) <= 23 and 0 <= int(minutes) <= 59


def task_document(schedule: Schedule, root: Path = REPO_ROOT) -> str:
    program, *arguments = schedule.command
    return devkit_schtasks.task_xml(
        program,
        devkit_schtasks.logged(LABEL, program, subprocess.list2cmdline(arguments), root),
        # One trigger, its repetition anchored at the day's hour: a daily trigger beside a
        # repetition anchored at midnight fired twice at 05:00, the scheduler refused the
        # second, and `schedule_health` read the job as overlapping every day (e699c33a).
        devkit_schtasks.repeating_trigger(RETRY_MINUTES, start=f"2020-01-01T{schedule.at}:00"),
        time_limit=TIME_LIMIT,
        working_dir=str(root),
        enabled=TASK_NAME not in harness_state.stood_down(),
    )


def crontab_line(schedule: Schedule) -> str:
    hours, _, minutes = schedule.at.partition(":")
    return f"{int(minutes)} {int(hours)} * * * {subprocess.list2cmdline(schedule.command)}"


def render_plan(schedule: Schedule, windows: bool = WINDOWS) -> str:
    lines = [
        f"schedule: {schedule.name} -- daily from {schedule.at}, looking every"
        f" {RETRY_MINUTES} minutes for an idle moment to do what the PC's use held",
        f"  runs: {subprocess.list2cmdline(schedule.command)}",
        "",
        "Every app winget reports behind is upgraded, new majors too: the per-user ones and",
        "uv's Pythons here, the per-machine ones and WSL by the elevated worker. Docker is",
        "stopped for its upgrade, containers and all, only when the PC is idle, and started",
        f"again after. Each move is in {ARTIFACT}.",
    ]
    if not windows:
        lines += [
            "",
            "  via crontab, which this installer does not edit:",
            f"    {crontab_line(schedule)}",
        ]
    return "\n".join(lines)


def install(
    schedule: Schedule, root: Path = REPO_ROOT, runner: Runner = run_command
) -> tuple[bool, str]:
    if not WINDOWS:
        return False, "not a Windows machine -- add this crontab line yourself:\n  " + crontab_line(
            schedule
        )
    ok, message = devkit_schtasks.register(schedule.name, task_document(schedule, root), runner)
    if not ok:
        return False, message
    return True, f"scheduled {schedule.name} daily at {schedule.at}"


def run_check(
    schedule: Schedule, runner: Runner = run_command, root: Path = REPO_ROOT
) -> tuple[int, str]:
    """`devkit_schtasks.run_check` against the document `--yes` would register."""
    if not WINDOWS:
        return devkit_schtasks.CHECK_CURRENT, "not a Windows machine -- nothing to query"
    return devkit_schtasks.run_check(schedule.name, task_document(schedule, root), runner)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="report whether the task is current")
    mode.add_argument(
        "--uninstall", action="store_true", help="remove the task (dry run unless --yes)"
    )
    mode.add_argument("--status", action="store_true", help="print what the scheduler holds")
    parser.add_argument(
        "--yes", action="store_true", help="apply: register the task, or confirm --uninstall"
    )
    parser.add_argument("--at", default=DEFAULT_TIME, help="daily start time, HH:MM (24-hour)")
    parser.add_argument(
        "--devkit",
        type=Path,
        default=REPO_ROOT,
        help="the static devkit checkout the task runs from (default: this one)",
    )
    return parser


def main(argv: list[str] | None = None, runner: Runner = run_command) -> int:
    parser = build_parser()
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    handled = installer_cli.answer(
        TASK_NAME,
        status=args.status,
        uninstall=args.uninstall,
        apply=args.yes,
        run=runner,
        windows=WINDOWS,
    )
    if handled is not None:
        return handled
    if not valid_time(args.at):
        parser.error(f"--at must be HH:MM in 24-hour time, not {args.at!r}")
    root = args.devkit.expanduser().resolve()
    if not runner_script(root).is_file():
        print(f"schedule: no runner at {runner_script(root)}", file=sys.stderr)
        return 2
    schedule = schedule_for(args.at, root)
    if args.check:
        code, message = run_check(schedule, runner, root)
        print(message, file=sys.stderr if code else sys.stdout)
        return code
    if not args.yes:
        print(render_plan(schedule))
        print("\nNothing was registered. Re-run with --yes to install.")
        return 0
    if BOXES_DIR in root.parts:
        print(
            f"schedule: {root} is an ephemeral box. Point --devkit at the static checkout.",
            file=sys.stderr,
        )
        return 2
    ok, message = install(schedule, root, runner)
    print(message, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
