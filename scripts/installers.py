#!/usr/bin/env python3
"""Keep every devkit installer's work current on this machine, with nobody remembering to.

Each `scripts/install-*.py` registers one thing -- a scheduled job, the global git
policy, or the Windows Terminal profile agent tabs open under -- and until this pass
existed the only thing that ran any of them was a person
reading a README. That is the failure the jobs were written to prevent, one tier up: a
job an installer never registered is invisible to `schedule_health.py`, which reads the
scheduler and so cannot report what was never there, and a job whose installer gained a
flag keeps running the old command line until somebody re-runs it by hand. On this
workstation two jobs had never been registered, and nothing anywhere could say so.

So this asks every installer the one question they all answer -- `--check`, exit 0
current, 1 needs (re)installing, 2 left alone -- and in `maintain` mode runs `--yes` on
each one that answered 1. It is itself a scheduled job (`install-installers-schedule.py`
registers it, daily and at logon), which makes that installer the one a machine needs run
by hand, and only once. `HELD_OUT` is the single exception: the elevated worker's
installer needs an administrator, which this unelevated pass is not.

**Which checkout.** Always the static one (`sweep.source_checkout`), whatever checkout
this file is run from: the registered command lines name the static checkout's scripts,
so that is the copy whose installers have to agree with the machine. Run from a
worktree, this spawns the static checkout's installers, not the worktree's.

**What a re-install can change, and the option it would lose.** `--yes` registers what
the installer builds *today*, which is how a gained flag is applied and a moved checkout
is followed. It is also why an option chosen at install time -- `--merge` on the
reconcile pass -- is remembered by nothing but the registered task, and a re-register
from defaults would silently drop it. `devkit.installers` in devkit's `projects.toml`
`[settings]` is where such options live: `"install-reconcile-task.py" = ["--merge"]` is
passed to that installer's `--check` and its `--yes` alike, so what is compared is what
is registered.

**Disabling is the installers' business, never this pass's.** A job the operator stood
down (`harness-switch.py --off --job <name>`) is registered *disabled* by its own
installer, which is what its `--check` expects to find; this pass skips nothing and
enables nothing. `install-git-policy.py` answers 2 for "nothing installed here" and is
left there on purpose: rewriting global git config on a machine that never opted in is a
decision, not maintenance.

Read-only by default: `status` runs every `--check` and writes the report in the
checkout it runs from; `maintain` is what the scheduler runs. The static checkout's
`logs/installers.log` is rewritten by every `maintain`, on a clean one too, so its mtime
says the job is alive -- and by nothing else (`artifact_root`).

**A job devkit stopped shipping is deleted here too** (`RETIRED`): removing its installer
leaves the task registered and firing at a missing script, and nothing else would ever
unregister it. So is one nobody listed (`abandoned`): a `devkit-` job no installer
here registers, whose command runs a script that is gone -- what a reverted installer
leaves behind.

**`uninstall` is the way back off a machine**, and it is the mode
`devkit_project.py --project devkit installers uninstall` drives. Dry until `--yes`, and safe to run twice: every
installer reports a thing that was already gone as removed rather than as a failure, so
a second pass over a decommissioned machine is a clean run. It takes `MAINTAINER` off
first, for the reason recorded there. What it does **not** touch is the checkout, the
`logs/` artifacts or `~/.claude` -- this removes what the installers *registered*, which
is the half that outlives a deleted clone and would otherwise keep firing against a path
that no longer exists.

Stdlib only, and every decision is an importable function tested in
`tests/test_installers.py`.
"""

from __future__ import annotations

import argparse
import ast
import csv
import datetime as _dt
import io
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import devkit_schtasks
import installer_cli
import harness_state
import project_registry
import sweep

REPO_ROOT = Path(__file__).resolve().parents[1]

# Rewritten every pass; `install-installers-schedule.py` advertises the same path to
# `schedule_health`, and `tests/test_scheduled_jobs.py` checks the two agree.
ARTIFACT = Path("logs/installers.log")

# The `projects.toml` setting holding per-installer options, keyed by installer file name.
SETTING = "devkit.installers"

# Found, never listed: a new installer is in scope the moment the file exists, which is
# the property `tests/test_installer_contract.py` holds every installer to.
INSTALLER_GLOB = "scripts/install-*.py"
# Found by that glob and not driven, by name, with the reason. Its `--yes` takes an
# administrator, so from this pass it could only ever fail, every day, on every PC, and
# `uninstall` could only refuse it. A person installs it by choice; its own `--check` says
# how it stands, and `fix_elevated.py` asks only when a request is waiting on a PC with none.
HELD_OUT = frozenset({"install-elevated-worker.py"})

# Jobs devkit no longer ships, by task name, with what replaced each. Deleting an
# installer leaves its task registered, firing at a script that is gone -- a failure
# every run, on every PC that ever installed it -- so `maintain` ends and deletes each one
# still registered, and `status` names it.
RETIRED: dict[str, str] = {
    "devkit-tray": "replaced by devkit's dashboard (scripts/devkit_dashboard.py)",
    "devkit-fleet-audit": "a daily session that only ever changed devkit; nothing replaced it",
}

# Per installer. Generous because `install-git-policy.py --yes` reads a tag out of git
# and the docker installers may wait on `schtasks` behind a busy scheduler; still finite,
# so one wedged installer cannot hold the whole pass past its own time limit.
TIMEOUT_SECONDS = 300

CURRENT = "current"
STALE = "stale"
LEFT_ALONE = "left alone"
REINSTALLED = "reinstalled"
FAILED = "failed"
REMOVED = "removed"
WOULD_REMOVE = "would remove"


Runner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]

# The selection vocabulary lives in `installer_cli` with the other command-line
# concepts; named here too so the pass and its tests read as one module.
MAINTAINER = installer_cli.MAINTAINER
short_name = installer_cli.short_name
parse_only = installer_cli.parse_only
select = installer_cli.select
uninstall_order = installer_cli.uninstall_order


def run_command(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    """Spawn an installer windowless: this runs under the scheduled `pythonw` job.

    A failure to spawn at all is a returncode rather than a traceback, so `check` has
    one thing to inspect and the pass goes on to the next installer.
    """
    try:
        return subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            check=False,
            timeout=TIMEOUT_SECONDS,
            creationflags=sweep.NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(list(argv), 3, "", str(exc))


@dataclass(frozen=True)
class Outcome:
    """One installer's verdict, as the artifact and the exit code consume it."""

    installer: str
    verdict: str
    detail: str


def discover(root: Path) -> list[Path]:
    """Every installer under `root` bar `HELD_OUT`, in name order so the report is stable."""
    return sorted(path for path in root.glob(INSTALLER_GLOB) if path.name not in HELD_OUT)


def task_name(script: Path) -> str:
    """The `TASK_NAME` an installer declares, read off its source without importing it.

    "" for an installer that registers no job (`install-git-policy.py`), and for a file
    that cannot be read: this feeds a report line about the ledger, not a decision.
    """
    try:
        tree = ast.parse(script.read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return ""
    for node in tree.body:
        if not (isinstance(node, ast.Assign) and len(node.targets) == 1):
            continue
        target = node.targets[0]
        value = node.value
        if isinstance(target, ast.Name) and target.id == "TASK_NAME":
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                return value.value
    return ""


def options_of(raw: object) -> dict[str, list[str]]:
    """`SETTING`'s value, as stored, as installer file name -> extra arguments.

    Lenient, because a scheduled task whose stdout goes nowhere must not crash on a
    hand-edited file: an entry that is not a list of strings is dropped rather than
    passed to an installer as something else.
    """
    if not isinstance(raw, dict):
        return {}
    return {
        str(name): list(arguments)
        for name, arguments in raw.items()
        if isinstance(arguments, list) and all(isinstance(item, str) for item in arguments)
    }


def read_options(root: Path) -> dict[str, list[str]]:
    """`SETTING` off the `projects.toml` of the checkout at `root`.

    Nothing where it is not set -- the state every installer's defaults are for -- and
    nothing for a missing or malformed `projects.toml`, so the pass still checks every
    installer at its defaults rather than stopping before its artifact.
    """
    try:
        raw = project_registry.setting(SETTING, repo_root=root)
    except (project_registry.RegistryError, OSError):
        return {}
    return options_of(raw)


def installer_argv(python: str, script: Path, mode: str, options: Sequence[str]) -> list[str]:
    """`<python> <installer> --check|--yes <options>`.

    The options go on both spellings so the check compares the command line the repair
    would register -- an option on `--yes` alone would be re-applied every pass by a
    check that never expected it.
    """
    return [python, str(script), mode, *options]


def last_line(result: subprocess.CompletedProcess[str]) -> str:
    """The installer's own last word, for a report line that names the cause."""
    text = (result.stderr or "").strip() or (result.stdout or "").strip()
    return text.splitlines()[-1] if text else f"exit {result.returncode}"


def usage_error(result: subprocess.CompletedProcess[str]) -> bool:
    """Whether the installer rejected its own command line.

    `argparse` exits 2 -- the contract's "left alone" -- and the pass first ran against
    installers that did not know `--check` yet, reading every one of them as a verdict.
    The `usage:` it prints first is the tell, and an option in `SETTING` the installer
    does not take must read as a failure rather than as a job deliberately left alone.
    """
    return result.returncode == 2 and "usage:" in (result.stderr or "")


def check(script: Path, python: str, options: Sequence[str], runner: Runner) -> Outcome:
    """One installer's `--check`, classified by the contract in `devkit_schtasks`.

    Any other exit code -- a traceback -- is a failure of the installer itself, and so
    is a rejected command line (`usage_error`); both are reported as one rather than read
    as "stale", which would have `maintain` run `--yes` on a broken installer.
    """
    result = runner(installer_argv(python, script, "--check", options))
    verdicts = {
        devkit_schtasks.CHECK_CURRENT: CURRENT,
        devkit_schtasks.CHECK_STALE: STALE,
        devkit_schtasks.CHECK_LEFT_ALONE: LEFT_ALONE,
    }
    verdict = verdicts.get(result.returncode)
    if verdict is None or usage_error(result):
        return Outcome(
            script.name, FAILED, f"--check exited {result.returncode}: {last_line(result)}"
        )
    return Outcome(script.name, verdict, last_line(result))


def repair(
    script: Path, python: str, options: Sequence[str], runner: Runner, stale: Outcome | None = None
) -> Outcome:
    """One installer's `--yes`. Idempotent by every installer's own contract (`/F`).

    A refusal keeps what `stale` -- the check -- said was wrong, which is the half a
    reader needs to know whether the refusal matters."""
    result = runner(installer_argv(python, script, "--yes", options))
    if result.returncode:
        why = f"; the check said: {stale.detail}" if stale else ""
        return Outcome(
            script.name, FAILED, f"--yes exited {result.returncode}: {last_line(result)}{why}"
        )
    return Outcome(script.name, REINSTALLED, last_line(result))


def reconcile(
    root: Path,
    apply: bool,
    options: dict[str, list[str]],
    runner: Runner | None = None,
    only: Sequence[str] = (),
) -> list[Outcome]:
    """Every installer's verdict, repaired where `apply` says to and the verdict allows.

    That includes the task this pass runs inside: a running task re-registers itself
    like any other, so long as the user may write it. `Access is denied` on one is a
    task an elevated shell registered (`devkit_schtasks.secured`), not a task replacing
    itself -- which is what 086329c7 read it as, from probe tasks an elevated session
    had registered.

    Installers run under the console interpreter beside this one, not `sys.executable`:
    under the scheduled job that is `pythonw.exe`, and a console-less child gets a fresh
    visible console for every `schtasks` and `git` an installer runs. `sweep.console_python`
    has the account.

    `runner` is resolved here rather than as a default argument, so a test that replaces
    `run_command` on the module replaces what `main` actually spawns with.

    `only` narrows the set to the installers named; empty is everything, which is what
    the scheduled pass always wants.
    """
    interpreter = sweep.console_python()
    spawn = runner or run_command
    chosen, missing = select(discover(root), only)
    outcomes = [Outcome(name, FAILED, "no installer of that name here") for name in missing]
    for script in chosen:
        extra = options.get(script.name, [])
        outcome = check(script, interpreter, extra, spawn)
        if apply and outcome.verdict == STALE:
            outcome = repair(script, interpreter, extra, spawn, outcome)
        outcomes.append(outcome)
    return outcomes


def remove(
    script: Path, python: str, options: Sequence[str], apply: bool, runner: Runner
) -> Outcome:
    """One installer's `--uninstall`, dry unless `apply`.

    Every installer treats "it was not there" as success, so a second pass over a machine
    already decommissioned is a clean run rather than thirteen failures -- which is what
    makes this safe to tick twice.
    """
    argv = [python, str(script), "--uninstall", *(["--yes"] if apply else []), *options]
    result = runner(argv)
    if result.returncode:
        return Outcome(
            script.name, FAILED, f"--uninstall exited {result.returncode}: {last_line(result)}"
        )
    return Outcome(script.name, REMOVED if apply else WOULD_REMOVE, last_line(result))


def decommission(
    root: Path,
    apply: bool,
    options: dict[str, list[str]],
    runner: Runner | None = None,
    python: str = "",
    only: Sequence[str] = (),
) -> list[Outcome]:
    """Take every installer's work off this machine, maintainer first.

    `only` narrows it to a ticked subset -- which is a partial decommission, and leaves
    `devkit-installers` running unless it was ticked too. That is the operator's call to
    make, and `render` says so rather than second-guessing it.
    """
    interpreter = python or sweep.console_python()
    spawn = runner or run_command
    chosen, missing = select(discover(root), only)
    return [Outcome(name, FAILED, "no installer of that name here") for name in missing] + [
        remove(script, interpreter, options.get(script.name, []), apply, spawn)
        for script in uninstall_order(chosen)
    ]


def _take_off(name: str, why: str, apply: bool, spawn: Runner) -> Outcome:
    """One registered job devkit no longer ships: ended and deleted under `apply`, else
    `STALE` saying `maintain` deletes it."""
    if not apply:
        return Outcome(name, STALE, f"retired, still registered: {why}")
    spawn(["schtasks", "/End", "/TN", name])
    done = spawn(devkit_schtasks.delete_argv(name))
    said = (done.stderr or done.stdout or "").strip()
    if done.returncode == 0:
        return Outcome(name, REMOVED, f"retired and deleted: {why}")
    return Outcome(name, FAILED, f"retired, but the delete failed: {said or 'no output'}")


def retire(apply: bool, runner: Runner | None = None) -> list[Outcome]:
    """An outcome per `RETIRED` job still registered here: deleted under `apply`, else
    `STALE` saying `maintain` deletes it. A job not registered says nothing."""
    spawn = runner or run_command
    return [
        _take_off(name, why, apply, spawn)
        for name, why in RETIRED.items()
        if spawn(["schtasks", "/Query", "/TN", name]).returncode == 0
    ]


# The prefix every devkit job's task name carries (`schedule_health.PREFIX`).
JOB_PREFIX = "devkit-"
LIST_ARGV = ("schtasks", "/Query", "/FO", "CSV", "/NH")
_SCRIPT = re.compile(r'"([^"]+\.pyw?)"|(\S+\.pyw?)\b')


def registered_jobs(spawn: Runner) -> list[str]:
    """Every root-folder `devkit-` task the scheduler holds; [] when it cannot say."""
    result = spawn(list(LIST_ARGV))
    if result.returncode != 0:
        return []
    names = set()
    for row in csv.reader(io.StringIO(result.stdout or "")):
        name = row[0].strip().removeprefix("\\") if row else ""
        if name.startswith(JOB_PREFIX) and "\\" not in name:
            names.add(name)
    return sorted(names)


def missing_scripts(registration: devkit_schtasks.Registration) -> list[str]:
    """The absolute `.py` paths a task's command line names that are not on disk."""
    line = f"{registration.command} {registration.arguments}"
    paths = [quoted or bare for quoted, bare in _SCRIPT.findall(line)]
    return [p for p in paths if Path(p).is_absolute() and not Path(p).exists()]


def abandoned(root: Path, apply: bool, runner: Runner | None = None) -> list[Outcome]:
    """Every `devkit-` job no installer here registers and whose command runs a script
    that is gone: deleted under `apply`, else `STALE`.

    `RETIRED` covers a job devkit stopped shipping on purpose; this is the one nobody
    lists. A reverted installer -- #957 reverting `install-fleet-audit.py` -- left
    `devkit-fleet-audit` registered on every PC it had reached, firing at a deleted
    `fleet-audit.py` and filing a failure on the ledger every morning (770a2524). Both
    halves are required before anything is deleted: a job some installer still names is
    that installer's to repair, and one whose scripts all exist may be anybody's.
    """
    spawn = runner or run_command
    known = {task_name(script) for script in root.glob(INSTALLER_GLOB)} | set(RETIRED)
    found = []
    for name in registered_jobs(spawn):
        if name in known:
            continue
        query = spawn(devkit_schtasks.query_xml_argv(name))
        registration = (
            devkit_schtasks.parse_task(query.stdout or "") if not query.returncode else None
        )
        gone = missing_scripts(registration) if registration else []
        if gone:
            why = f"no installer registers it and its script is gone: {', '.join(gone)}"
            found.append(_take_off(name, why, apply, spawn))
    return found


def stood_down_without_installer(names: frozenset[str], root: Path) -> list[str]:
    """Ledger entries no installer here registers -- a job renamed or retired after it
    was stood down, which nothing else would ever mention again."""
    known = {task_name(script) for script in root.glob(INSTALLER_GLOB)}
    return sorted(name for name in names if name not in known)


def render(
    outcomes: Sequence[Outcome], orphans: Sequence[str], when: _dt.datetime, mode: str
) -> str:
    attention = sum(outcome.verdict in {STALE, FAILED} for outcome in outcomes)
    head = (
        f"# installers {when.isoformat(timespec='seconds')} [{mode}] -- {attention} need attention"
    )
    lines = [f"{o.installer}: {o.verdict} -- {o.detail}" for o in outcomes]
    lines += [
        f"stood down: {name} -- no installer here registers it; "
        f"`harness-switch.py --on --job {name}` forgets it"
        for name in orphans
    ]
    return "\n".join([head, *lines, ""])


def exit_code(outcomes: Sequence[Outcome]) -> int:
    """2 when an installer failed, 1 when one is still stale, else 0.

    `status` therefore exits 1 on a machine with a pending install, which makes it a
    check in its own right; `maintain` exits 1 only when a repair was refused.
    """
    if any(outcome.verdict == FAILED for outcome in outcomes):
        return 2
    if any(outcome.verdict == STALE for outcome in outcomes):
        return 1
    return 0


def write_artifact(text: str, root: Path) -> None:
    path = root / ARTIFACT
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "mode",
        nargs="?",
        default="status",
        choices=("status", "maintain", "uninstall"),
        help=(
            "status: run every installer's --check and report (default). maintain: what "
            "the scheduler runs -- also --yes on each one that needs it, named so a "
            "changed default cannot silently make the job a no-op. uninstall: take every "
            "installer's work off this machine, dry unless --yes."
        ),
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="apply an `uninstall`; ignored by the read-only and self-healing modes",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=("explicitly do not apply -- the default, and redundant on the command line"),
    )
    parser.add_argument(
        "--only",
        default="",
        help=(
            "comma-separated installer names to act on, `install-` and `.py` optional "
            "(e.g. `tray,reap-schedule`). Empty means all, which is what the scheduled "
            "pass wants"
        ),
    )
    # Accepted and ignored, for one reason: a job was registered passing it, and a usage
    # error would stop that job before its artifact until the next `maintain`
    # re-registers it without. `--running-under` since #427. Drop it once no
    # registration or caller on a machine names it.
    parser.add_argument("--running-under", default="", help=argparse.SUPPRESS)
    parser.add_argument(
        "--devkit",
        type=Path,
        default=REPO_ROOT,
        help=(
            "a devkit checkout; the static checkout it belongs to is what is reconciled, "
            "and where `maintain` writes the artifact -- `status` and `uninstall` write "
            "it in this checkout (default: this one)"
        ),
    )
    return parser.parse_args(sys.argv[1:] if argv is None else argv)


def artifact_root(mode: str, devkit: Path, static: Path) -> Path:
    """Where this run's report goes: the static checkout for `maintain` only.

    That file is the scheduled job's -- its mtime is what says the job is alive, and a
    fix-pass finding cites what it says. A `status` run from a worktree wrote over it, so
    a read-only look erased the evidence a finding named (1ef5ea5f) and reset the job's
    heartbeat without the job having run."""
    return static if mode == "maintain" else devkit


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    devkit = args.devkit.expanduser().resolve()
    root = sweep.source_checkout(devkit)
    options = read_options(root)
    only = parse_only(args.only)
    if args.mode == "uninstall":
        # `--dry-run` wins over `--yes`, which only matters if a caller ever sends both:
        # the safe reading of a contradictory instruction is the one that changes nothing.
        outcomes = decommission(root, args.yes and not args.dry_run, options, only=only)
    else:
        outcomes = reconcile(root, args.mode == "maintain", options, only=only)
        if not only:
            outcomes += retire(args.mode == "maintain")
            outcomes += abandoned(root, args.mode == "maintain")
    orphans = stood_down_without_installer(harness_state.stood_down(), root)
    text = render(outcomes, orphans, _dt.datetime.now(), args.mode)
    write_artifact(text, artifact_root(args.mode, devkit, root))
    print(text, end="")
    return exit_code(outcomes)


if __name__ == "__main__":
    sys.exit(main())
