#!/usr/bin/env python3
"""Which kind of PC this is, for who takes the heavy jobs: `workstation` or `worker`.

    machine_role.py                    # what this machine is, and what that means
    machine_role.py --set worker       # the PC nobody uses: heavy work comes here first
    machine_role.py --set workstation  # the PC a person works at: heavy work only as fallback
    machine_role.py --set unset        # back to ordering by free memory alone

Every PC fires the same scheduled jobs at the same minute, and `job_claims` used to order
them by free memory alone (`job_claims.delay_seconds`). That is a race a busy desk wins
whenever it has memory free for a moment, so the PC a person works at kept picking up
fixers, test runs and queue sessions while an idle laptop watched. A role says it outright.

- **`worker`** claims a heavy job the moment it sees one, as every PC does today.
- **`workstation`** leaves a heavy job for `job_claims.WORKER_FIRST` from when it first
  saw it (`job_claims.Sightings`), and claims it only if it is still unclaimed then --
  but only while some worker's heartbeat is fresh (`job_claims.live_workers`): a worker
  says it is alive from its after-merge pass, so one that is off, asleep or offline
  costs nothing once its beat ages out. One alive but short of memory or disk never
  claims, so the job falls back to the workstation and is late rather than lost.
- **unset** (`""`, the default) is today's behaviour.

What is heavy is the caller's to say, and listed in `scripts/CLAUDE.md`: the medium tier,
the local end-to-end tier, a fixer session, and a queue `run` or `agent` task. Everything
cheap -- the fix trigger, ship, an elevated request, the reconcile -- ignores the role
when it decides whether to run. Ship, the reconcile and the stale-process reaper do fire
less often on a `workstation` (`by_role`).

**The setting is this machine's, in `<projects-root>/.devkit-machine.json`**, beside
`devkit.fixPass` (`project_registry.MACHINE_KEYS`): `"devkit.machineRole"`, read through
`project_registry.setting` and nowhere else. `--set` writes the machine file.

Tested in `tests/test_machine_role.py`.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import devkit_jsonc
import project_registry
import projects_root

REPO_ROOT = Path(__file__).resolve().parents[1]

SETTING = "devkit.machineRole"
WORKSTATION = "workstation"
WORKER = "worker"
UNSET = ""
ROLES = (WORKSTATION, WORKER)
# What `--set` takes for "no role": an empty string is not a word a person can type.
UNSET_WORD = "unset"

EXIT_OK = 0
EXIT_USAGE = 2

MEANING = {
    WORKER: "takes heavy jobs (medium tier, local e2e, fixer sessions, queue run/agent) at once",
    WORKSTATION: "leaves heavy jobs to a worker, and takes one only when none has claimed it",
    UNSET: "no role: PCs are ordered by free memory alone, as before roles existed",
}


def role_value(value: object) -> str:
    """The role a stored value names; `UNSET` for anything absent or misspelt, which is
    today's behaviour rather than a guess at either."""
    return value if isinstance(value, str) and value in ROLES else UNSET


def role_here(root: Path | None = None) -> str:
    """This machine's role, off the machine file at the projects root `root` (default:
    the one this checkout resolves). `UNSET` when it cannot be read, a malformed machine
    file included."""
    where = projects_root.projects_root(REPO_ROOT) if root is None else root
    try:
        return role_value(project_registry.setting(SETTING, root=where))
    except (project_registry.RegistryError, OSError):
        return UNSET


def role_beside(devkit_root: Path) -> str:
    """The role the machine beside the devkit checkout at `devkit_root` has, so a pass
    handed a root in a test reads that root's files and never the live ones."""
    return role_here(projects_root.projects_root(devkit_root))


def by_role(usual: int, workstation: int, root: Path | None = None) -> int:
    """`workstation` on a PC a person works at, `usual` on a worker or one with no role.

    How often a background job fires, for the jobs that run on every PC whatever its
    role: they are cheap once and not every two minutes, on a desk short of memory."""
    return workstation if role_here(root) == WORKSTATION else usual


def dispatches_beside(devkit_root: Path) -> bool:
    """Whether the machine beside the devkit checkout at `devkit_root` runs its fix pass
    on `dispatch`: a worker that does not can never send a fixer, so its beat says so
    and a workstation's fix-pass sends do not wait for it (`job_claims.DISPATCHES`)."""
    try:
        mode = project_registry.setting(
            "devkit.fixPass", root=projects_root.projects_root(devkit_root)
        )
    except (project_registry.RegistryError, OSError):
        return False
    return mode == "dispatch"


# The VS Code workspace file the machine settings lived in before `.devkit-machine.json`.
RETIRED_WORKSPACE = "alex-projects.code-workspace"


def adopt_retired(root: Path) -> dict[str, object]:
    """Copy each `project_registry.MACHINE_KEYS` setting the retired workspace file at the
    projects root `root` holds into a new machine file, when there is no machine file;
    what was adopted, {} for nothing.

    #901 dropped the one-shot migration once "both PCs" had run it, but the fleet had
    three: desktop-b9fc8vp was offline from 2026-11-12, came back on 2026-12-10 with
    `"devkit.fixPass": "dispatch"` and its holds in that file alone, and from then read
    as `off`, so its ledger piled up seventy rows nothing drained (fleet audit
    2026-12-11). A machine file that exists is never touched: it is the PC's answer."""
    machine = root / project_registry.MACHINE_FILE_NAME
    if machine.exists():
        return {}
    try:
        text = (root / RETIRED_WORKSPACE).read_text(encoding="utf-8")
        settings = devkit_jsonc.loads(text).get("settings") or {}
    except (OSError, ValueError, AttributeError):
        return {}
    if not isinstance(settings, dict):
        return {}
    adopted = {k: v for k, v in settings.items() if k in project_registry.MACHINE_KEYS}
    if adopted:
        try:
            project_registry.write_machine(machine, adopted)
        except OSError:
            return {}  # the next cycle tries again
    return adopted


def adopt_retired_beside(devkit_root: Path) -> str:
    """`adopt_retired` for the machine beside `devkit_root`; a line saying what, or ""."""
    root = projects_root.projects_root(devkit_root)
    adopted = adopt_retired(root)
    if not adopted:
        return ""
    keys = ", ".join(sorted(adopted))
    return f"adopted {keys} from the retired {RETIRED_WORKSPACE} into {root}"


def describe(role: str, where: Path) -> str:
    """The line `machine_role.py` prints for `role`."""
    shown = role or UNSET_WORD
    return f"machine role: {shown} -- {MEANING[role]}\n  ({SETTING} in {where})"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--set",
        dest="role",
        choices=(*ROLES, UNSET_WORD),
        help=f"write this machine's role into {project_registry.MACHINE_FILE_NAME}",
    )
    parser.add_argument(
        "--root", type=Path, default=None, help="the projects root the machine file is in"
    )
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    root = projects_root.from_flags(args.root, REPO_ROOT)
    machine = root / project_registry.MACHINE_FILE_NAME
    try:
        if args.role is not None:
            wanted = UNSET if args.role == UNSET_WORD else args.role
            project_registry.set_machine_setting(SETTING, wanted, root=root)
    except (project_registry.RegistryError, OSError) as exc:
        print(f"machine_role: cannot write {machine}: {exc}", file=sys.stderr)
        return EXIT_USAGE
    print(describe(role_here(root), machine))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
