#!/usr/bin/env python3
"""Register `fleet-audit.py run` as a daily OS task, on every PC.

Every PC registers it; one audits each day. The job claims `audit-<date>` before doing
anything (`job_claims.AUDIT`), and only a PC whose fix pass dispatches may, so the
others' fires end in a log line. That is why it is safe to install everywhere, and why it
must be: the auditor has to run on a day the workstation is off.

**06:30**, after the night's release (02:00), adoption (03:00) and machine upkeep
(05:00), so the auditor sees what the night did, and before the morning status toast
(09:00).

**Read-only by default.** `--yes` installs, `--check` reports what is registered and
whether it still matches what `--yes` would register, and the bare invocation prints the
plan. Tested in `tests/test_install_fleet_audit.py`.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import devkit_schtasks
import harness_state
import installer_cli
import sweep

REPO_ROOT = Path(__file__).resolve().parents[1]
TASK_NAME = "devkit-fleet-audit"
# Upkeep, not branch delivery: standing the delivery jobs down must not blind the audit.
GROUP = "maintenance"
LABEL = "Scheduled: Fleet Audit"
ARTIFACT = "logs/scheduled-fleet-audit.log"
WINDOWS = os.name == "nt"
DEFAULT_AT = "06:30"

Runner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]


def run_command(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(argv), capture_output=True, text=True, check=False)


def audit_script(root: Path = REPO_ROOT) -> Path:
    return root / "scripts" / "fleet-audit.py"


def wrapper_script(root: Path = REPO_ROOT) -> Path:
    return root / "scripts" / "log-wrap.py"


def windowless(python: str) -> str:
    """The interpreter the task's `<Command>` names, so the daily fire opens no console.
    A wrapper for `devkit_schtasks.windowless`, for `install-release-schedule.windowless`'s
    reason: what belongs here is the call site, and `console` is its inverse."""
    return devkit_schtasks.windowless(python)


def console(python: str) -> str:
    """`python.exe` beside `pythonw.exe`: `log-wrap.py` spawns this one with
    `CREATE_NO_WINDOW`, which Windows ignores for a GUI-subsystem child
    (`install-release-schedule.console`, `scripts/windowless-jobs.md`)."""
    if os.path.basename(python).lower() != "pythonw.exe":
        return python
    candidate = os.path.join(os.path.dirname(python), "python.exe")
    return candidate if os.path.isfile(candidate) else python


def audit_arguments(python: str, root: Path = REPO_ROOT) -> str:
    """`log-wrap.py --always <label> -- <python> fleet-audit.py run`, every path quoted:
    a failed fire is then filed on the ledger like every other job's."""
    return " ".join(
        [
            f'"{wrapper_script(root).resolve()}"',
            "--always",
            f'"{LABEL}"',
            "--",
            f'"{console(python)}"',
            f'"{audit_script(root).resolve()}"',
            "run",
        ]
    )


@dataclass(frozen=True)
class Schedule:
    name: str
    python: str
    root: Path
    at: str

    @property
    def arguments(self) -> str:
        return audit_arguments(self.python, self.root)

    @property
    def command(self) -> str:
        return f'"{windowless(self.python)}" {self.arguments}'


def schedule_for(at: str = DEFAULT_AT, root: Path = REPO_ROOT, python: str = "") -> Schedule:
    return Schedule(name=TASK_NAME, python=python or sys.executable, root=root, at=at)


def valid_time(at: str) -> bool:
    hours, _, minutes = at.partition(":")
    if not (hours.isdigit() and minutes.isdigit()) or len(hours) != 2 or len(minutes) != 2:
        return False
    return 0 <= int(hours) <= 23 and 0 <= int(minutes) <= 59


def task_document(schedule: Schedule) -> str:
    """The Windows registration. `working_dir` because `log-wrap.py` resolves `logs/`
    from the cwd; an hour's limit because gathering and launching take minutes, and a
    wedged run under `IgnoreNew` would suppress every later one."""
    return devkit_schtasks.task_xml(
        windowless(schedule.python),
        schedule.arguments,
        devkit_schtasks.daily_trigger(schedule.at),
        working_dir=str(schedule.root),
        time_limit="PT1H",
        enabled=TASK_NAME not in harness_state.stood_down(),
    )


def crontab_line(schedule: Schedule) -> str:
    hours, _, minutes = schedule.at.partition(":")
    return f"{int(minutes)} {int(hours)} * * * {schedule.command}"


def render_plan(schedule: Schedule, windows: bool = WINDOWS) -> str:
    lines = [
        f"schedule: {schedule.name} -- daily at {schedule.at}",
        f"  runs: {schedule.command}",
        "",
        "One PC a day claims the audit, gathers every PC's state over SSH and GitHub's,",
        "and sends one session to fix whatever is not closing. The other PCs' fires exit.",
        "",
        f"  log: {ARTIFACT}",
    ]
    if not windows:
        lines += [
            "",
            "  via crontab, which this installer does not edit for you:",
            f"    {crontab_line(schedule)}",
        ]
    return "\n".join(lines)


def install(schedule: Schedule, runner: Runner = run_command) -> tuple[bool, str]:
    if not WINDOWS:
        return False, "not a Windows machine -- add this crontab line yourself:\n  " + crontab_line(
            schedule
        )
    ok, message = devkit_schtasks.register(schedule.name, task_document(schedule), runner)
    return (True, f"scheduled {schedule.name} daily at {schedule.at}") if ok else (False, message)


def run_check(schedule: Schedule, runner: Runner = run_command) -> tuple[int, str]:
    if not WINDOWS:
        return (
            devkit_schtasks.CHECK_CURRENT,
            "not a Windows machine -- nothing this installer can query",
        )
    return devkit_schtasks.run_check(schedule.name, task_document(schedule), runner)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--uninstall", action="store_true", help="remove the registered task")
    mode.add_argument("--status", action="store_true", help="print what the scheduler holds")
    mode.add_argument("--check", action="store_true", help="report whether the task is current")
    parser.add_argument(
        "--yes", action="store_true", help="apply: register, or confirm --uninstall"
    )
    parser.add_argument("--at", default=DEFAULT_AT, help="daily start time, HH:MM (24-hour)")
    parser.add_argument(
        "--devkit",
        type=Path,
        default=REPO_ROOT,
        help="the static devkit checkout the task runs from (default: this one)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    handled = installer_cli.answer(
        TASK_NAME,
        status=args.status,
        uninstall=args.uninstall,
        apply=args.yes,
        run=run_command,
        windows=WINDOWS,
    )
    if handled is not None:
        return handled
    if not valid_time(args.at):
        parser.error(f"--at must be HH:MM in 24-hour time, not {args.at!r}")
    root = args.devkit.expanduser().resolve()
    if not audit_script(root).is_file():
        print(f"schedule: no fleet audit at {audit_script(root)}", file=sys.stderr)
        return 2
    if args.yes and sweep.source_checkout(root) != root:
        print(
            f"schedule: {root} is a temporary checkout; point --devkit at the static one.",
            file=sys.stderr,
        )
        return 2
    schedule = schedule_for(args.at, root)
    if args.check:
        code, message = run_check(schedule)
        print(message, file=sys.stderr if code else sys.stdout)
        return code
    if not args.yes:
        print(render_plan(schedule))
        print("\nNothing was registered. Re-run with --yes to install.")
        return 0
    ok, message = install(schedule)
    print(message, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
