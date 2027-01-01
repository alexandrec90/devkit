#!/usr/bin/env python3
"""Which scheduled jobs this PC runs: all of them, or only the ones coding needs.

    machine_jobs.py               # what this PC runs, and what it leaves off
    machine_jobs.py --set coding  # only what keeps a PC someone codes on working
    machine_jobs.py --set all     # every job again

Either `--set` changes the setting alone; `installers.py maintain` then registers each job
on or off to match, and does so daily anyway.

`machine_role.py` says who takes a heavy job *first*, and a `workstation` still takes one
when no worker does. The owner's laptop has too little memory for that: it should never run
a scraper or a test tier, whoever else is off (2027-01-01). Its 14 jobs had been disabled by
hand, which reads as a fault, so the PC was red on the dashboard; and
`harness-switch.py --off --job` is a kill switch that is reported after a week. This is the
third thing, a choice with no end: the jobs it leaves off are registered disabled, and
nothing reports them (`harness_state.stood_down`, `schedule_health.without_setting`).

**Every job is on one of the two lists**, and `tests/test_machine_jobs.py` fails a new
installer that is on neither: a job nobody placed would run on a laptop by default.

The setting is this PC's own, `"devkit.jobs"` in `<projects-root>/.devkit-machine.json`
(`project_registry.MACHINE_KEYS`).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import project_registry
import projects_root

REPO_ROOT = Path(__file__).resolve().parents[1]

SETTING = "devkit.jobs"
CODING_ONLY = "coding"
ALL = "all"

# What a PC someone codes on needs: its checkouts synced, its changes shipped, its tools and
# keys current, and what sessions leave behind cleaned up.
CODING = frozenset(
    {
        # The gateway behind this PC's dashboard links. It forwards to the PC that runs each
        # dashboard, so it hosts none; devkit's own page alone runs here, and only when it is
        # opened while its PC is off.
        "devkit-dashboards",
        "devkit-docker-prune",
        "devkit-docker-stop-idle",
        "devkit-elevated",
        "devkit-fix-trigger",
        "devkit-global-tools",
        "devkit-installers",
        "devkit-machine-apps",
        "devkit-reap-stale",
        "devkit-secrets",
        "devkit-ship",
        "devkit-worktree-reconcile",
    }
)
# Everything else: scrapers, test tiers, unattended sessions, releases, reports.
OTHER = frozenset(
    {
        "devkit-after-merge",
        "devkit-collectors",
        "devkit-fix-pass",
        "devkit-local-e2e",
        "devkit-medium-tier",
        "devkit-notify",
        "devkit-rc-servers",
        "devkit-release",
        "devkit-resources",
        "devkit-upgrade-projects",
        "devkit-workspace-status",
    }
)

EXIT_OK = 0
EXIT_USAGE = 2


def off_here(repo_root: Path | None = None) -> frozenset[str]:
    """The jobs the PC around the checkout `repo_root` leaves off by choice.

    None when the setting is absent, misspelt or cannot be read: a job that stops with
    nobody having said so is the worse mistake."""
    try:
        value = project_registry.setting(SETTING, repo_root=repo_root or REPO_ROOT)
    except (project_registry.RegistryError, OSError):
        return frozenset()
    return OTHER if value == CODING_ONLY else frozenset()


def describe(off: frozenset[str], where: Path) -> str:
    """What `machine_jobs.py` prints."""
    if not off:
        return f"jobs: all of them\n  ({SETTING} in {where})"
    return (
        f"jobs: only what coding needs\n  on:  {', '.join(sorted(CODING))}\n"
        f"  off: {', '.join(sorted(off))}\n  ({SETTING} in {where})"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--set",
        dest="jobs",
        choices=(CODING_ONLY, ALL),
        help=f"write this PC's choice into {project_registry.MACHINE_FILE_NAME}",
    )
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    machine = projects_root.projects_root(REPO_ROOT) / project_registry.MACHINE_FILE_NAME
    try:
        if args.jobs is not None:
            project_registry.set_machine_setting(SETTING, args.jobs, repo_root=REPO_ROOT)
    except (project_registry.RegistryError, OSError) as exc:
        print(f"machine_jobs: cannot write {machine}: {exc}", file=sys.stderr)
        return EXIT_USAGE
    print(describe(off_here(), machine))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
