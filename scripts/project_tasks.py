#!/usr/bin/env python3
"""Which project owns which Windows scheduled task, and which hand-made task no one does.

The fix pass judged two kinds of task: devkit's own `devkit-` jobs and the scheduled
collectors, whose task is named after their project. Any other task on the machine was
invisible to it, however it failed. `SeaweedFS data-lake pool` is data-lake's -- its
installer is `data-lake/scripts/storage-node.py` -- and was disabled for three weeks with
its last run stopped mid-flight, and nothing filed it, because nothing knew whose it was.

**A project claims its tasks in its `.devkit.toml`:**

    [schedule]
    tasks = ["SeaweedFS data-lake pool"]

`declared` reads that from every registered project, and `fix_loop.job_findings` judges
those tasks with devkit's own and files a failure against the claiming project, whose
fixer then works in that project's checkout. A project registered later is read the same
way on the next pass; nothing here lists projects.

**And a task nobody claims is a finding, not a blind spot.** `unowned` names every task in
the scheduler's root folder whose `Author` is blank -- what `Register-ScheduledTask` or the
Task Scheduler UI leaves on a task a person made -- that no project claims and that is not
devkit's. Vendors' tasks carry their author (`NVIDIA Corporation`, `Microsoft
Corporation`), devkit's carry `devkit`, and Windows' own live in subfolders, so none of
them is asked about. Its fixer gives the task an owner: claims it in the project whose
code it runs, or moves its script into one first. Four kinds are not asked about either: a
vendor's task registered with no author (`VENDOR_TASKS`, `runs_only_installed`), one the PC's machine file
lists as its person's own (`PERSONAL_SETTING`), whose script belongs in no public repo,
one with no trigger (`NO_TRIGGER`), which the scheduler never starts, and one a live agent
session is running out of its own job folder (`runs_session_scratch`). And the pass files
only one still there `UNOWNED_AFTER` its first sight (`standing`): a probe is gone by then.

    project_tasks.py            # every claimed task and its project, then the unowned

Tested in `tests/test_project_tasks.py`.
"""

from __future__ import annotations

import csv
import io
import json
import re
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable, Iterable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "hooks"))
import devkit_schtasks
import harness_config
import schedule_health


def committed_manifest(checkout: Path) -> str | None:
    """The `.devkit.toml` on `checkout`'s `origin/HEAD`, as text; None when unreadable.

    The working tree is the person's checkout, and it lags its default branch whenever
    the after-merge sync leaves it alone: host-scripts' claim of "Dell Idle Blank" merged
    at 16:08 on 2026-11-26, the checkout stayed behind on three uncommitted files, and the
    16:11 pass refiled the task as unowned (002f2388). A claim counts once it is merged."""
    for ref in ("origin/HEAD", "origin/main", "origin/master"):
        try:
            done = subprocess.run(
                ["git", "show", f"{ref}:{harness_config.MANIFEST_NAME}"],
                cwd=checkout,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
                check=False,
                creationflags=schedule_health.NO_WINDOW,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if done.returncode == 0:
            return done.stdout
    return None


def _tasks_in(text: str) -> tuple[str, ...]:
    """The `[schedule] tasks` in manifest `text`; none when it does not parse."""
    try:
        return harness_config.from_dict(tomllib.loads(text)).schedule.tasks
    except tomllib.TOMLDecodeError:  # `from_dict` itself never raises
        return ()


def declared(
    root: Path,
    projects: Iterable[str],
    committed: Callable[[Path], str | None] = committed_manifest,
) -> dict[str, str]:
    """`{task: project}` for each task a registered project's `.devkit.toml` claims.

    A claim in either the working tree or the committed default branch counts, so a
    checkout behind its merged claim does not file the task as unowned.
    A task two projects claim stays with the first in `projects` -- the workspace's
    order -- so a duplicate never moves a finding between fixers from pass to pass."""
    owners: dict[str, str] = {}
    for project in projects:
        checkout = root / project
        if not checkout.is_dir():
            continue
        tasks: list[str] = []
        if (checkout / harness_config.MANIFEST_NAME).is_file():
            tasks.extend(harness_config.load(checkout).schedule.tasks)
        merged = committed(checkout)
        if merged is not None:
            tasks.extend(_tasks_in(merged))
        for task in tasks:
            owners.setdefault(task, project)
    return owners


def github_manifest(slug: str) -> str | None:
    """`.devkit.toml` on `slug`'s (`owner/name`) default branch, read from GitHub: ""
    when GitHub says the project has none (a 404), None when `gh` could not answer.

    The two differ because only the first is an answer: reading a `gh` that failed as a
    project claiming nothing filed alex-pc's data-lake and offline-ai tasks as nobody's
    on a pass that ran the very fix for them (830c2de3, e4b99995)."""
    argv = ["gh", "api", f"repos/{slug}/contents/{harness_config.MANIFEST_NAME}"]
    try:
        done = subprocess.run(
            [*argv, "-H", "Accept: application/vnd.github.raw"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
            check=False,
            creationflags=schedule_health.NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode == 0:
        return done.stdout
    return "" if "HTTP 404" in (done.stderr or "") else None


def declared_remotely(
    remote: dict[str, str], fetch: Callable[[str], str | None] = github_manifest
) -> dict[str, str] | None:
    """`{task: project}` claimed by each registered project with no checkout here
    (`remote`, `{project: "owner/name"}`), read off its default branch on GitHub; None
    when any of them could not be read, since a task may be that project's.

    A project's installer can register its task on a PC that carries no checkout of it:
    alex-pc runs data-lake's `SeaweedFS data-lake pool` and offline-ai's
    `offline-ai-router`, and `declared`, reading checkouts alone, filed both as nobody's
    (5782fe75, c58105a0)."""
    owners: dict[str, str] = {}
    for project, slug in sorted(remote.items()):
        text = fetch(slug)
        if text is None:
            return None
        for task in _tasks_in(text):
            owners.setdefault(task, project)
    return owners


# `Schedule Type` of a task with no trigger: the scheduler never starts it, so it is no
# scheduled job and cannot go unwatched. An SSH session makes one to run a command in the
# desktop session, then deletes it: `as-alexa-once` lived minutes and was filed (d5a4346c).
NO_TRIGGER = "On demand only"


def hand_made(stdout: str) -> list[str]:
    """The root-folder tasks in `schtasks /Query /FO CSV /V` output with a trigger and no
    `Author`."""
    names: set[str] = set()
    for row in csv.DictReader(io.StringIO(stdout)):
        raw = row.get("TaskName") or ""
        name = raw.lstrip("\\")
        if raw == "TaskName" or not name or "\\" in name:
            continue  # a repeated header, or a task in a subfolder: Windows' own
        if (row.get("Schedule Type") or "").strip() == NO_TRIGGER:
            continue
        # `schtasks` prints a blank author as `N/A`, as it does every empty field.
        if (row.get("Author") or "").strip() in ("", schedule_health.NEVER):
            names.add(name)
    return sorted(names)


# A vendor's task registered with no `Author`, so `hand_made` cannot tell it from a
# person's: Git for Windows' installer leaves this one (a7f49a45, desktop-b9fc8vp), and
# `machine-apps.py` keeps Git current besides.
VENDOR_TASKS = frozenset({"Git for Windows Updater"})

# A task whose whole action is an installed program and bare flags: no script, inline
# command or document, so no project's code and nothing to claim. Edge registers its three
# `PlatformExperiencesHelper_*` tasks with no `Author` (b3186f30, 941ed96f, 4e316065).
# Program Files takes an administrator to write, so a person's own script is not there.
INSTALLED_PROGRAM = re.compile(
    r'"?[a-z]:\\Program Files(?: \(x86\))?\\(?:(?!\.exe)[^":])+\.exe"?(?:\s+[-/]{1,2}[\w-]+)*\s*',
    re.I,
)


def runs_only_installed(action: str) -> bool:
    """Every command in `action` (joined with ` ; `, as `actions` does) is an installed
    program given nothing but flags."""
    return all(INSTALLED_PROGRAM.fullmatch(each) for each in action.split(" ; "))


# A command naming a file in a Claude Code job's own folder: a session's scratch, deleted
# with the job, so no project's code.
SESSION_JOB = re.compile(r"[a-z]:[\\/][^\":]*?[\\/]\.claude[\\/]jobs[\\/][\w-]+(?=[\\/])", re.I)

# How long after its session last recorded its state (`state.json`) a scratch task is still
# that session's to remove. Past it, or with the folder gone, the task was left behind and
# is a finding. A day, since a session waiting on something long writes nothing meanwhile.
SESSION_GRACE = 24 * 60 * 60


def session_heard(folder: str) -> float | None:
    """When the session of the job folder `folder` last recorded its state, as a Unix time;
    None when the folder or its `state.json` is gone."""
    try:
        return (Path(folder) / "state.json").stat().st_mtime
    except OSError:
        return None


def runs_session_scratch(action: str) -> bool:
    """Every command in `action` (joined with ` ; `, as `actions` does) runs out of the job
    folder of a session heard from within `SESSION_GRACE`.

    PR 1402's QA session timed six tasks for nine minutes and removed them; a pass in
    between filed each, asking for a project to claim a script in `~/.claude/jobs`
    (ef8e8156, cd9137c9, 53e39e44, fb058fc5, 03cad8e5, fc1cb92c)."""
    for each in action.split(" ; "):
        folder = SESSION_JOB.search(each)
        if folder is None:
            return False
        heard = session_heard(folder.group())
        if heard is None or time.time() - heard > SESSION_GRACE:
            return False
    return True


# The machine file's list of a PC's own tasks: ones its person made for that PC alone,
# whose scripts have no place in any repository -- every repository here is public. On
# desktop-b9fc8vp, `RDP Jiggler` keeps a work VM's session open and names it, and
# `Virtual display only` sets up that PC's virtual display (23b96228, 3f3c28a1).
# `project_registry.MACHINE_KEYS` spells it too.
PERSONAL_SETTING = "devkit.personalTasks"


def personal(root: Path | None = None) -> frozenset[str]:
    """The task names this PC's machine file lists under `PERSONAL_SETTING`; none when it
    lists none or cannot be read, so a broken file asks about every task, as before."""
    import project_registry

    try:
        value = project_registry.setting(PERSONAL_SETTING, [], root=root)
    except project_registry.RegistryError:
        return frozenset()
    if not isinstance(value, list):
        return frozenset()
    return frozenset(name for name in value if isinstance(name, str))


# How many seconds a task stays listed as unowned before a pass files it. A session's or a
# check's probe lives for minutes, wherever its script sits, and a pass that fired in
# between filed each one. A job somebody means to keep is still there an hour later.
UNOWNED_AFTER = 60 * 60

# `{task: when a pass first saw it unowned}`, in Unix time, under devkit's checkout.
UNOWNED_SEEN = Path("logs") / "unowned-tasks.json"


def standing(names: list[str], devkit_dir: Path, now: float, write: bool = True) -> list[str]:
    """The `names` that passes have seen unowned for `UNOWNED_AFTER` or longer by `now`.

    A name missing from one pass is forgotten, so its clock starts again. A read-only pass
    (`write=False`) records nothing. Anything unreadable is "first seen now", the side
    that waits (7a8c24e5, d5f3dc33, bd0708bd)."""
    path = devkit_dir / UNOWNED_SEEN
    try:
        held = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        held = {}
    before = held if isinstance(held, dict) else {}
    seen = {}
    for name in names:
        first = before.get(name)
        seen[name] = first if isinstance(first, (int, float)) and first <= now else now
    if write and seen != held:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(seen, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        except OSError:
            pass  # unwritten, the next pass sees each first again
    return [name for name in names if now - seen[name] >= UNOWNED_AFTER]


def unowned(stdout: str, claimed: Iterable[str]) -> list[str]:
    """The hand-made tasks in `stdout` that are not devkit's or a vendor's
    (`VENDOR_TASKS`, `runs_only_installed`), nor a live session's scratch
    (`runs_session_scratch`), and that no project claims."""
    taken = frozenset(claimed) | VENDOR_TASKS
    runs = actions(stdout)
    return [
        name
        for name in hand_made(stdout)
        if not name.startswith(schedule_health.PREFIX)
        and name not in taken
        and not runs_only_installed(runs.get(name, ""))
        and not runs_session_scratch(runs.get(name, ""))
    ]


def unowned_on_machine(claimed: Iterable[str]) -> list[str]:
    """`unowned` asked of this machine's scheduler; [] when it cannot be asked."""
    stdout = schedule_health.scheduler_csv()
    return [] if stdout is None else unowned(stdout, claimed)


# What `schtasks /Query /FO CSV /V` prints as the `Task To Run` of a task with more than one.
SEVERAL_ACTIONS = "Multiple actions"


def commands_of(task: str) -> list[str]:
    """Every action of the registered root-folder `task`, off its document; [] when that
    cannot be read."""
    try:
        said = subprocess.run(
            devkit_schtasks.query_xml_argv(task),
            capture_output=True,
            text=True,
            errors="replace",
            timeout=30,
            check=False,
            creationflags=schedule_health.NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    return devkit_schtasks.task_commands(said.stdout or "") if said.returncode == 0 else []


def actions(stdout: str) -> dict[str, str]:
    """`{task: what it runs}` for the root-folder tasks in `schtasks /Query /FO CSV /V`
    output: its `Task To Run`, the command and arguments the scheduler starts.

    An unowned task's row said only its name, and finding the script it ran -- under
    `C:\\ProgramData\\monitor-idle\\`, outside every repo -- took a sweep a
    `Get-ScheduledTask` and a grep of every transcript (d8acaabd). The output has a row per
    trigger, and says only `SEVERAL_ACTIONS` of a task with more than one command, so
    those are asked of the task itself (`commands_of`) and joined with ` ; `. A live
    session's task of two scratch commands was called unowned over that (QA of #1404)."""
    runs: dict[str, str] = {}
    for row in csv.DictReader(io.StringIO(stdout)):
        raw = row.get("TaskName") or ""
        name = raw.lstrip("\\")
        action = (row.get("Task To Run") or "").strip()
        if raw == "TaskName" or not name or "\\" in name or not action:
            continue
        if action == schedule_health.NEVER or name in runs:
            continue
        if action == SEVERAL_ACTIONS:
            action = " ; ".join(dict.fromkeys(commands_of(name))) or action
        runs[name] = action
    return runs


def actions_on_machine() -> dict[str, str]:
    """`actions` asked of this machine's scheduler; {} when it cannot be asked."""
    stdout = schedule_health.scheduler_csv()
    return {} if stdout is None else actions(stdout)


def main(argv: list[str] | None = None) -> int:
    del argv
    import devkit_project  # the registry reader; heavy, and only the CLI needs it
    import project_registry

    root = project_registry.projects_root(Path(__file__).resolve().parents[1])
    if not root.is_dir():
        print(f"no projects root at {root}", file=sys.stderr)
        return 2
    projects = devkit_project.known_projects()
    owners = declared(root, projects)
    import fix_verify  # `elsewhere`: the registered projects this PC carries no checkout of

    devkit_dir = Path(__file__).resolve().parents[1]
    remote = declared_remotely(fix_verify.elsewhere(devkit_dir))
    if remote is None:
        print("GitHub could not be asked for a project with no checkout here", file=sys.stderr)
    owners = {**(remote or {}), **owners}
    for task, project in sorted(owners.items()):
        print(f"{project}: {task}")
    mine = personal(root)
    for task in sorted(mine):
        print(f"personal: {task}")
    lost = unowned_on_machine([*owners, *mine])
    runs = actions_on_machine() if lost else {}
    for task in lost:
        print(f"UNOWNED: {task}" + (f" -- runs: {runs[task]}" if task in runs else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
