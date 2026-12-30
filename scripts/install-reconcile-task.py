#!/usr/bin/env python3
"""Install the recurring `worktree.py reconcile` run as a Windows Scheduled Task.

Reconcile is the half of the ephemeral tier that costs no attention — but only if
something runs it. Nothing in this workspace could: `CronCreate` lives in one agent
session and expires with it, a VS Code task needs a click, and a Stop hook would have
every parallel session racing on `leases.json`, which has no locking. So the runner is
the operating system's, which is the only scheduler here that outlives a session, a
reboot, and a closed editor.

**What the scheduled run is allowed to do, and what it is not.** It runs with `--yes`,
so it genuinely destroys boxes — that is the point, and `reconcile_action` is what
makes it safe: a box holding work is never touched, at any age, under any disk
pressure. It runs with `--no-merge` by default, so merging a PR stays a human decision.
Flip that with `--merge` here, which is label-gated: only a green PR carrying the
`automerge` label is squash-merged, so applying the label *is* the review decision and
everything unlabelled still waits for a human. Pass `--merge-label ""` for the
unguarded version that merges anything green.

It also carries `--checkouts`, which brings the *static* checkouts up to their remotes
(`worktree.sync_checkouts`). That half destroys nothing and refuses any checkout
holding work, and it is the reason this task is worth having installed even in a
workspace with no boxes at all: without it a merged PR leaves the local default branch
behind, and the next session opens on a tree that predates the work it is continuing.
`--no-checkouts` schedules the box pass alone.

Every knob it passes is visible in `schtasks /query /tn <name> /xml`, and the task is
removed by `--uninstall`, so nothing about it is hidden state.

Windows-only by nature. On any other platform it says so and exits 0 rather than
failing: this is a workstation convenience, not part of any gate.

The argv builders are pure and tested in `tests/test_install_reconcile_task.py`; the
`schtasks` calls are the thin shell.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import devkit_schtasks
import installer_cli
import harness_state
import machine_role
import sweep

REPO_ROOT = Path(__file__).resolve().parents[1]

TASK_NAME = "devkit-worktree-reconcile"

# Branch delivery: this job exists to move agent branches along, so
# `harness-switch.py --off --group jobs` stands it down. `tests/test_installer_contract.py`
# holds the switch's list to the installers that say this.
GROUP = "delivery"

DEFAULT_INTERVAL_MINUTES = 15
# On a `workstation` (`machine_role.py`): a typical pass on alex-pc took over four minutes,
# the longest ten (2026-12-30). Its checkouts can then be this far behind their remotes.
# `workspace-status.WORKSTATION_STALE_HOURS` is set past it.
WORKSTATION_INTERVAL_MINUTES = 4 * 60

# The most a pass is budgeted, however far off its next fire is: the task's own time limit
# (`devkit_schtasks.DEFAULT_TIME_LIMIT`, an hour) ends a pass that ignores it.
BUDGET_CEILING_S = 60 * 60

# How long before its next fire a pass must have ended (`pass_budget`): a pass still
# running when the scheduler fires again skips that fire. It covers the one call a
# deadline cannot cut short -- a reap's tree ended at the bound and given its grace --
# and the log written after. 3fa66640: the 00:30 pass of 2026-11-07 ran past 00:45.
BUDGET_MARGIN_S = 3 * 60


def pass_budget(minutes: int) -> int:
    """The `--budget` a pass every `minutes` runs with: the interval, or
    `BUDGET_CEILING_S` where that is shorter, less `BUDGET_MARGIN_S`, and never less than
    half of it."""
    seconds = min(minutes * 60, BUDGET_CEILING_S)
    return max(seconds // 2, seconds - BUDGET_MARGIN_S)


# Where this job's account of itself lives -- `worktree.write_reconcile_log` writes it,
# and `schedule_health.ARTIFACTS` sends a reader here when the scheduler reports a
# failure. Declared on the installer because that is the one place that knows a job
# exists at all; `tests/test_scheduled_jobs.py` checks it against `worktree.py`'s own
# constant rather than trusting the copy.
ARTIFACT = "logs/reconcile.log"

# The `log-wrap.py --always` label the task runs under (`devkit_schtasks.logged`), which
# files each failed run on the harness-events ledger. Its files are
# `logs/scheduled-worktree-reconcile[.failed].log` -- the captured console, traceback
# included -- beside `ARTIFACT`, which stays the runner's own account of the pass; the
# two slug apart so neither overwrites the other.
LABEL = "Scheduled: Worktree Reconcile"

# Resolved once, at import, so a test can force the Windows path without touching
# `os.name` itself. That distinction is not stylistic: `pathlib` reads `os.name` to
# decide whether `Path(...)` builds a `WindowsPath`, so a test that patches the global
# makes every subsequent bare `Path(...)` raise `NotImplementedError` on a POSIX
# runner. It passed here and failed in CI, in code the patch was never aimed at.
WINDOWS = os.name == "nt"


def worktree_script(root: Path = REPO_ROOT) -> Path:
    return root / "scripts" / "worktree.py"


# The interpreter for the task's own `<Command>`. At a fifteen-minute interval a console
# window is not a cosmetic complaint: it steals focus while you are typing, and the
# natural response is to delete the task, which silently removes the workspace's only
# automatic cleanup. Windowless also means no stdout at all, which is why
# `worktree.write_reconcile_log` exists. `devkit_schtasks.windowless` owns the resolution
# and the venv-stub failure that consolidated the installers' copies of it.
windowless = devkit_schtasks.windowless


def reconcile_arguments(
    script: Path,
    root: Path,
    automerge: bool = False,
    min_free_gb: float = 0.0,
    checkouts: bool = True,
    merge_label: str = sweep.AUTOMERGE_LABEL,
) -> str:
    """The arguments the scheduled task runs, as one string — the interpreter excluded.

    `<Exec>` splits the program from its arguments, so `python` is not in the result;
    it is the `<Command>`. The string is still built here rather than as argv because
    it is also what the dry run prints and what `schtasks /Query` reports back, and
    those have to be the same text to be comparable.

    Paths are wrapped in double quotes because `Desktop\\vs_code` sits under a user
    profile whose name can, and on other machines does, contain spaces.

    `--root`, the projects root, is passed explicitly rather than left to the default. A
    scheduled task starts in `system32`, and `worktree.py` resolves its default root
    relative to its own location — which works, but silently depends on the checkout
    never moving. Naming it makes a moved checkout fail loudly instead.
    """
    parts = [
        f'"{script}"',
        "reconcile",
        "--root",
        f'"{root}"',
        "--merge" if automerge else "--no-merge",
        # Named rather than left to the default, like every other knob here: the
        # command string is what `schtasks /query` shows, and this half of the pass
        # runs git commands in checkouts a person is working in.
        "--checkouts" if checkouts else "--no-checkouts",
        "--yes",
    ]
    if automerge and merge_label:
        parts += ["--merge-label", merge_label]
    if min_free_gb > 0:
        parts += ["--min-free-gb", str(min_free_gb)]
    return " ".join(parts)


def with_budget(arguments: str, minutes: int) -> str:
    """`arguments` for a task firing every `minutes`, holding each pass to its
    `pass_budget` so it has ended before the next fire."""
    return f"{arguments} --budget {pass_budget(minutes)}"


def task_document(python: str, arguments: str, minutes: int, root: Path = REPO_ROOT) -> str:
    """The task XML registering (or replacing) the recurring pass, under `log-wrap.py`
    (`devkit_schtasks.logged`) and started in `root`, where the wrapper writes `logs/`.

    Every fifteen minutes rather than hourly: the tier's whole promise is that a merged
    PR stops costing disk within minutes, and an hourly job would leave a box's
    containers and volumes up for most of an hour after they became garbage. A PC a person
    works at trades that for its memory (`WORKSTATION_INTERVAL_MINUTES`).

    Registered from a document rather than `schtasks /SC MINUTE` because the flags that
    spelling supports do not include the ones that decide whether this runs at all on a
    laptop — see `devkit_schtasks`. That is not a hypothetical here: this task was found
    stopped for five days.
    """
    return devkit_schtasks.task_xml(
        python,
        devkit_schtasks.logged(LABEL, python, arguments, root),
        devkit_schtasks.repeating_trigger(minutes),
        working_dir=str(root),
        # Lands disabled when the jobs tier is stood down. `harness-switch.py --off
        # jobs` records the whole group, not just the tasks that existed when it
        # ran, so an installer executed afterwards must not hand the operator back
        # a running job they had switched off.
        enabled=TASK_NAME not in harness_state.stood_down(),
    )


def uninstall_argv(name: str) -> list[str]:
    """This module's own name for it, because its tests are written against that; the
    argv itself is `installer_cli`'s."""
    return installer_cli.uninstall_argv(name)


def query_argv(name: str) -> list[str]:
    return installer_cli.query_argv(name)


def _run_argv(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    """`devkit_schtasks.Runner` shape: a spawn failure is a returncode, not a traceback."""
    try:
        return subprocess.run(list(argv), capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(list(argv), 1, "", str(exc))


def query_or_remove(args: argparse.Namespace) -> int | None:
    """The `--status` and `--uninstall` modes; None when neither was asked for.

    Delegates rather than deciding. This module carried a copy of the logic and so did
    three others, and all four had drifted from what the six installers wired later do:
    a task that was already gone read as a *failure* here and as success there, so one
    tick of the workspace's uninstall verb would report both for the same machine state.
    `installer_cli.query_or_remove` is the single implementation now.
    """
    handled = installer_cli.query_or_remove(
        args.name,
        status=args.status,
        uninstall=args.uninstall,
        apply=args.apply,
        run=_run_argv,
    )
    if handled is None:
        return None
    code, message = handled
    print(message)
    return code


def build_parser() -> argparse.ArgumentParser:
    """Every knob the scheduled command carries, read-only unless `--yes`."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--install", action="store_true", default=True)
    mode.add_argument("--uninstall", action="store_true")
    mode.add_argument("--status", action="store_true")
    mode.add_argument(
        "--check",
        action="store_true",
        help="report whether the registered task is the one this checkout would register",
    )
    parser.add_argument("--name", default=TASK_NAME)
    parser.add_argument(
        "--minutes",
        type=int,
        default=machine_role.by_role(DEFAULT_INTERVAL_MINUTES, WORKSTATION_INTERVAL_MINUTES),
    )
    parser.add_argument(
        "--merge",
        dest="automerge",
        action="store_true",
        help=(
            "let the scheduled run squash-merge green PRs carrying the label named by "
            "--merge-label (off by default)"
        ),
    )
    parser.add_argument(
        "--merge-label",
        default=sweep.AUTOMERGE_LABEL,
        help=(
            "with --merge, only merge green PRs carrying this label; pass an empty "
            f"string to merge any green PR (default: {sweep.AUTOMERGE_LABEL})"
        ),
    )
    parser.add_argument(
        "--no-checkouts",
        dest="checkouts",
        action="store_false",
        help=(
            "schedule the box pass only; static checkouts are left wherever they are "
            "parked and a merged PR stops advancing the local default branch again"
        ),
    )
    parser.add_argument("--min-free-gb", type=float, default=0.0)
    parser.add_argument("--root", type=Path, default=None, help="the projects root")
    parser.add_argument("--yes", dest="apply", action="store_true", help="actually call schtasks")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)

    if not WINDOWS:
        print("install-reconcile-task: Windows-only; nothing to do here.")
        return 0

    handled = query_or_remove(args)
    if handled is not None:
        return handled

    # `sys.executable` is whichever interpreter installed this, which is the one that
    # will still be there in an hour. A bare `python` would resolve against a PATH the
    # scheduler does not necessarily share.
    # Box-aware (see `projects_root.projects_root`): the installed task carries this path
    # verbatim, so installing from a box would have scheduled a reconcile pass pointed
    # at a directory holding no checkouts -- every fifteen minutes, silently.
    if args.apply and sweep.source_checkout(REPO_ROOT) != REPO_ROOT:
        # The registered command carries this checkout's path verbatim, and a box is
        # destroyed by the very pass being scheduled -- so this installs a task that
        # works until the next reconcile and then fails silently every fifteen minutes
        # forever. `source_checkout`, not `BOXES_DIR_NAME in parts`: that test looked for
        # `.worktrees/` only and waved an agent CLI's `--worktree` checkout -- the kind
        # `claude --worktree` and `codex --worktree` cut -- through to register a task that
        # died with the branch.
        #
        # Only on `--yes`: printing the plan from a box is how an agent reads what the
        # install would do, and refusing that would break the read-only mode in the
        # place it is most often invoked from.
        print(
            f"install-reconcile-task: {REPO_ROOT} is a temporary checkout (an ephemeral box "
            f"or an agent CLI's --worktree checkout). Run this from the static devkit checkout.",
            file=sys.stderr,
        )
        return 2

    root = sweep.projects_root.from_flags(args.root, REPO_ROOT).resolve()
    python = windowless(sys.executable)
    arguments = with_budget(
        reconcile_arguments(
            worktree_script(),
            root,
            args.automerge,
            args.min_free_gb,
            args.checkouts,
            args.merge_label,
        ),
        args.minutes,
    )
    if args.check:
        code, message = devkit_schtasks.run_check(
            args.name, task_document(python, arguments, args.minutes), _run_argv
        )
        print(message, file=sys.stderr if code else sys.stdout)
        return code
    if not args.apply:
        parked = "ON -- merged PRs advance each checkout's default branch"
        merging = (
            f"ON -- green PRs labelled `{args.merge_label}` are squash-merged"
            if args.automerge and args.merge_label
            else "ON -- any green PR is squash-merged"
            if args.automerge
            else "off"
        )
        print(
            f'Would run: "{python}" {arguments}\n\n'
            f"  every     {args.minutes} minutes\n"
            f"  merging   {merging}\n"
            f"  checkouts {parked if args.checkouts else 'off -- boxes only'}\n"
            f"  on battery runs anyway, and catches up a fire it slept through\n\n"
            f"Dry run -- re-run with --yes."
        )
        return 0
    ok, out = devkit_schtasks.register(
        args.name, task_document(python, arguments, args.minutes), _run_argv
    )
    print(out or f"installed {args.name} (every {args.minutes} minutes)")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
