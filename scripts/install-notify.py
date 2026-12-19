#!/usr/bin/env python3
"""Install the alert listener, `notify-listen.py`, as a Windows Scheduled Task.

`notify-listen.py` explains the listener: it shows every alert sent to the owner's ntfy
topic as a toast on the workstation. It is **resident**: it starts at logon and runs
until sign-out, so the task carries no execution time limit (`PT0S`).

**A 15-minute repetition beside the logon trigger** restarts a listener that died or
stopped, while `MultipleInstancesPolicy` `IgnoreNew` turns each fire into nothing as long
as one runs (`schedule_health.OVERLAP_EXPECTED`). That is also how it picks up a topic
set after logon and a PC that became the workstation. Merged code needs no fire: the
listener stops when a file it runs is replaced, and the supervisor the task runs starts
the merged one at once (`resident.supervise`).

Not run under `log-wrap.py`, as no resident job is; the listener appends
`logs/notify-listen.log` itself.

Registered on every PC: the listener exits at once on any PC but the workstation and
wherever no topic is set. Windows-only by nature; elsewhere it says so and exits 0.
Tested in `tests/test_install_notify.py`.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path, PureWindowsPath

sys.path.insert(0, str(Path(__file__).resolve().parent))
import devkit_schtasks
import harness_state
import installer_cli
import sweep

REPO_ROOT = Path(__file__).resolve().parents[1]

TASK_NAME = "devkit-notify"

# Machine maintenance: standing the branch-delivery tier down leaves alerts on.
GROUP = "maintenance"

# Written by the listener itself (`notify-listen.ARTIFACT`); `tests/test_scheduled_jobs.py`
# holds the two equal.
ARTIFACT = "logs/notify-listen.log"

NO_TIME_LIMIT = "PT0S"
RESTART_MINUTES = 15

# See `install-reconcile-task.py` for why this is resolved once at import.
WINDOWS = os.name == "nt"

windowless = devkit_schtasks.windowless


def listener_script(root: Path = REPO_ROOT) -> Path:
    return root / "scripts" / "notify-listen.py"


def listener_arguments(script: Path) -> str:
    """The task's arguments, the interpreter excluded."""
    return f'"{script}"'


def task_document(python: str, arguments: str, script: Path) -> str:
    """The task XML, started in the checkout whose `logs/` the listener writes."""
    root = str(PureWindowsPath(script).parent.parent)
    return devkit_schtasks.task_xml(
        python,
        arguments,
        devkit_schtasks.logon_trigger() + devkit_schtasks.repeating_trigger(RESTART_MINUTES),
        time_limit=NO_TIME_LIMIT,
        working_dir=root,
        enabled=TASK_NAME not in harness_state.stood_down(),
    )


def _run_argv(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    """`devkit_schtasks.Runner` shape: a spawn failure is a returncode, not a traceback."""
    try:
        return subprocess.run(list(argv), capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(list(argv), 1, "", str(exc))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--uninstall", action="store_true")
    mode.add_argument("--status", action="store_true")
    mode.add_argument(
        "--check",
        action="store_true",
        help="report whether the registered task is the one this checkout would register",
    )
    parser.add_argument("--yes", dest="apply", action="store_true", help="actually call schtasks")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)

    handled = installer_cli.answer(
        TASK_NAME,
        status=args.status,
        uninstall=args.uninstall,
        apply=args.apply,
        run=_run_argv,
        windows=WINDOWS,
    )
    if handled is not None:
        return handled
    if not WINDOWS:
        print("install-notify: Windows-only; nothing to do here.")
        return 0
    if args.apply and sweep.source_checkout(REPO_ROOT) != REPO_ROOT:
        print(
            f"install-notify: {REPO_ROOT} is a temporary checkout. Run this from the "
            f"static devkit checkout, which outlives the boxes.",
            file=sys.stderr,
        )
        return 2

    script = listener_script()
    python = windowless(sys.executable)
    document = task_document(python, listener_arguments(script), script)
    if args.check:
        code, message = devkit_schtasks.run_check(TASK_NAME, document, _run_argv)
        print(message, file=sys.stderr if code else sys.stdout)
        return code
    if not args.apply:
        print(
            f'Would run: "{python}" {listener_arguments(script)}\n\n'
            f"  at        logon, resident until sign-out; restarted within\n"
            f"            {RESTART_MINUTES} minutes if it stops\n"
            f"  shows     every alert on DEVKIT_NTFY_TOPIC as a toast, on the workstation\n\n"
            f"Dry run -- re-run with --yes."
        )
        return 0
    ok, out = devkit_schtasks.register(TASK_NAME, document, _run_argv)
    print(out or f"installed {TASK_NAME} (at logon, resident)")
    if ok:
        # Registering does not start it; the next logon would.
        started = _run_argv(["schtasks", "/Run", "/TN", TASK_NAME])
        if started.returncode:
            print(f"install-notify: registered, but could not start it: {started.stderr}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
