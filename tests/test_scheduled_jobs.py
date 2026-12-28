"""The contract every unattended devkit job has to satisfy, checked across all of them.

Each installer has its own suite for what it *does*. This one exists because the failure
that actually happened was not inside any job -- it was a job that no installer here had
ever registered, and so no suite was looking at:

    devkit-docker-prune, registered by hand with `schtasks /Create /SC DAILY`,
    running `pythonw.exe docker-maint.py prune --generic`.

Every property the other two jobs were carefully given, that one lacked. It skipped
every fire on battery, waited for ten minutes of idle, never caught up a missed run --
and, the part that made it undiagnosable, it wrote nothing anywhere. It had been exiting
1 for a day when someone asked where a fresh agent would go to find out why, and the
honest answer was: nowhere. `schtasks` had a `Last Result` of 1 and that was the entire
record.

So the properties are asserted **for every job at once**, from the installers rather than
from a list written here, and a new job that forgets one fails this file rather than
waiting to be noticed:

1. It is registered by an installer in this repo -- not by hand, and not by a flag
   spelling that cannot express the settings a laptop needs.
2. It goes through `devkit_schtasks`, which is where those settings live.
3. It names the artifact it leaves (`ARTIFACT`), and that artifact is under `logs/`.
4. `schedule_health.ARTIFACTS` points at that same file, so the session-start line that
   reports the failure also says where to read about it.

What this cannot check is that a live machine's registered task still matches its
installer -- `schedule_health` answers a different question (is it running at all), and
the registered command is not readable from CI. Re-running an installer is idempotent
(`/F`), which is the cheap way to make a machine agree with the repo again.
"""

from __future__ import annotations

import ast
import os
import sys
from pathlib import Path

import pytest
from support import ELEVATED_EXEMPTION, REPO_ROOT, load_script

schedule_health = load_script("scripts/schedule_health.py")

# Every installer that registers a scheduled task, found rather than listed: a new
# `scripts/install-*.py` is in scope the moment it defines a `TASK_NAME`.
INSTALLERS = sorted(REPO_ROOT.glob("scripts/install-*.py"))


def scheduled_installers() -> list[tuple[str, object]]:
    """`(path stem, module)` for every installer that registers a devkit job.

    `install-git-policy.py` defines no `TASK_NAME` -- it installs git hooks, not a
    scheduled task -- and drops out here without needing to be named.
    """
    found = []
    for path in INSTALLERS:
        module = load_script(f"scripts/{path.name}")
        name = getattr(module, "TASK_NAME", "")
        if isinstance(name, str) and name.startswith(schedule_health.PREFIX):
            found.append((path.name, module))
    return found


JOBS = scheduled_installers()
IDS = [name for name, _module in JOBS]


def test_there_is_at_least_one_job_to_check():
    """A discovery-based suite that finds nothing passes vacuously, which is the one
    way a test like this rots without anyone noticing."""
    assert JOBS, f"no scheduled-job installers found under {REPO_ROOT / 'scripts'}"


@pytest.mark.parametrize(("name", "module"), JOBS, ids=IDS)
def test_a_job_is_registered_through_the_document_builder(name, module):
    """`schtasks /Create /SC ...` cannot express the three settings that decide whether a
    job on a laptop runs at all, so it silently inherits the server defaults. That is
    what the hand-registered prune task did."""
    assert (REPO_ROOT / "scripts" / name).read_text(encoding="utf-8").count("devkit_schtasks"), (
        f"{name} does not go through devkit_schtasks"
    )
    assert hasattr(module, "task_document")


@pytest.mark.parametrize(("name", "module"), JOBS, ids=IDS)
def test_a_job_names_the_artifact_it_leaves(name, module):
    """An unattended job runs windowless: its stdout goes nowhere at all. A job with no
    artifact is a job whose only record of a failure is an integer in the scheduler."""
    artifact = getattr(module, "ARTIFACT", "")
    assert artifact, (
        f"{name} registers {module.TASK_NAME} but names no ARTIFACT. Wrap the command in "
        f"`log-wrap.py --always` (see install-docker-prune.py) or point ARTIFACT at the "
        f"log its runner already writes."
    )
    if name in ELEVATED_EXEMPTION:
        # It writes nowhere but its admin-only folder, so `logs/` is the one place it
        # cannot be; still a file a reader can open.
        assert artifact.startswith("C:/ProgramData/devkit/"), f"{name}: {artifact}"
        return
    assert artifact.startswith("logs/"), f"{name}: {artifact} is not under logs/"


@pytest.mark.parametrize(("name", "module"), JOBS, ids=IDS)
def test_the_session_start_report_points_at_that_artifact(name, module):
    """`schedule_health` prints the failure line; the pointer is the only thing on it a
    reader can act on."""
    assert schedule_health.ARTIFACTS.get(module.TASK_NAME) == module.ARTIFACT


def test_the_pointer_table_has_no_entries_for_jobs_that_no_longer_exist():
    """The other direction: a stale entry sends a reader to a file nothing writes."""
    known = {module.TASK_NAME for _name, module in JOBS}
    assert set(schedule_health.ARTIFACTS) == known


# --- each job's artifact really is the file its runner writes -------------------
#
# The assertions above prove the three declarations agree with each other. They cannot
# prove any of them is true, because the runner is a different script. One test per job
# closes that, against the runner's own constant.


def test_reconcile_writes_the_file_its_installer_advertises():
    installer = load_script("scripts/install-reconcile-task.py")
    worktree = load_script("scripts/worktree.py")
    assert installer.ARTIFACT == worktree.RECONCILE_LOG


def test_the_fix_pass_writes_the_file_its_installer_advertises():
    installer = load_script("scripts/install-fix-pass-task.py")
    runner = load_script("scripts/fix-pass.py")
    watchdog = load_script("scripts/fix-pass-watchdog.py")
    assert installer.ARTIFACT == runner.ARTIFACT.as_posix() == watchdog.ARTIFACT.as_posix()


def test_the_release_pass_writes_the_file_its_installer_advertises():
    """Same shape as the prune: `release-pipeline.py` writes no artifact of its own --
    most of its runs are clicks, and `devkit_project.plan_command` wraps those. The
    wrapper is what gives the scheduled caller one, so the claim here is about the label.

    The label differs from the clicked task's deliberately, and that is asserted rather
    than left to the comment: the two slugging to one file would let the next morning's
    click erase the only record of what fired at 2am.
    """
    installer = load_script("scripts/install-release-schedule.py")
    devkit_project = load_script("scripts/devkit_project.py")
    log_wrap = load_script("scripts/log-wrap.py")
    assert installer.ARTIFACT == f"logs/{log_wrap.slug(installer.LABEL)}.log"
    assert "--always" in installer.schedule_for(root=REPO_ROOT).arguments
    clicked = devkit_project.ACTIONS["release"].label
    assert log_wrap.slug(installer.LABEL) != log_wrap.slug(clicked)


def test_the_scheduled_release_never_loses_the_predicate_that_makes_it_affordable():
    """`--if-needed` is the difference between a nightly release and a nightly tag.

    Without it this job would cut a release for a doc fix and open an adoption PR in
    every consumer to deliver nothing -- and `--yes` without `--if-needed` is the exact
    shape that edit would take, since both live in one tuple that is easy to trim.
    """
    installer = load_script("scripts/install-release-schedule.py")
    arguments = installer.schedule_for(root=REPO_ROOT).arguments
    assert "--if-needed" in arguments
    assert "--yes" in arguments


def test_the_upgrade_pass_writes_the_file_its_installer_advertises():
    installer = load_script("scripts/install-upgrade-schedule.py")
    upgrade = load_script("scripts/upgrade-project.py")
    assert installer.ARTIFACT == upgrade.ARTIFACT.as_posix()


def test_the_prune_writes_the_file_its_installer_advertises():
    """`docker-maint.py` writes no artifact of its own -- it is a script with several
    callers, most of them interactive. The wrapper is what gives the scheduled caller
    one, so here the claim is about the label the wrapper is given."""
    installer = load_script("scripts/install-docker-prune.py")
    log_wrap = load_script("scripts/log-wrap.py")
    assert installer.ARTIFACT == f"logs/{log_wrap.slug(installer.LABEL)}.log"
    assert "--always" in installer.prune_arguments(r"C:\py\pythonw.exe", root=Path(r"C:\ws"))


def test_the_stop_idle_pass_writes_the_file_its_installer_advertises():
    """Same shape as the prune, same runner even: `docker-maint.py` writes no artifact
    of its own, so the claim is about the label the wrapper is given."""
    installer = load_script("scripts/install-docker-stop-idle.py")
    log_wrap = load_script("scripts/log-wrap.py")
    assert installer.ARTIFACT == f"logs/{log_wrap.slug(installer.LABEL)}.log"
    assert "--always" in installer.stop_idle_arguments(r"C:\py\pythonw.exe", root=Path(r"C:\ws"))


def test_the_rc_server_pass_writes_the_file_its_installer_advertises():
    """This one writes its own artifact rather than being wrapped, for the same reason
    `global-tools.py` does: the content that matters is a line per served project, which
    only the runner can render."""
    installer = load_script("scripts/install-rc-schedule.py")
    runner = load_script("scripts/rc-servers.py")
    assert installer.ARTIFACT == runner.ARTIFACT.as_posix()


def test_the_scheduled_rc_pass_never_loses_the_mode_that_makes_it_do_anything():
    """`maintain` is the difference between a job and a no-op.

    `rc-servers.py`'s default mode is `status`, which is read-only by design, so an argv
    that lost the word would register a task that fires every fifteen minutes forever
    and repairs nothing -- while `schtasks` reported `Last Result: 0` throughout.
    """
    installer = load_script("scripts/install-rc-schedule.py")
    assert "maintain" in installer.schedule_for(root=REPO_ROOT).command


def test_the_reap_pass_writes_the_file_its_installer_advertises():
    """Same shape as the rc pass: a line per finding, which only the runner can render."""
    installer = load_script("scripts/install-reap-schedule.py")
    runner = load_script("scripts/reap-stale.py")
    assert installer.ARTIFACT == runner.ARTIFACT.as_posix()


def test_the_scheduled_reap_pass_never_loses_the_mode_that_makes_it_do_anything():
    """`reap-stale.py`'s default mode is `status`, read-only by design, for the reason
    `rc-servers.py`'s is: a task that lost the word would fire forever and reap nothing."""
    installer = load_script("scripts/install-reap-schedule.py")
    assert "maintain" in installer.schedule_for(root=REPO_ROOT).command


def test_the_dashboard_gateway_writes_the_file_its_installer_advertises():
    installer = load_script("scripts/install-dashboards.py")
    runner = load_script("scripts/dashboards.py")
    assert installer.ARTIFACT == runner.ARTIFACT.as_posix()


def test_the_dashboard_gateway_is_never_given_an_execution_time_limit():
    """Resident: an hour's limit would close every dashboard port an hour after logon. The repetition is what restarts a gateway that died."""
    installer = load_script("scripts/install-dashboards.py")
    script = installer.dashboards_script(REPO_ROOT)
    xml = installer.task_document("pythonw.exe", installer.dashboards_arguments(script), script)
    assert "<ExecutionTimeLimit>PT0S</ExecutionTimeLimit>" in xml
    assert "<LogonTrigger>" in xml
    assert "<Interval>PT15M</Interval>" in xml
    assert "<MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>" in xml


def test_the_alert_listener_writes_the_file_its_installer_advertises():
    installer = load_script("scripts/install-notify.py")
    runner = load_script("scripts/notify-listen.py")
    assert installer.ARTIFACT == runner.ARTIFACT.as_posix()


def test_the_alert_listener_is_never_given_an_execution_time_limit():
    """Resident, like the gateway: a limit would end the toasts that long after logon."""
    installer = load_script("scripts/install-notify.py")
    script = installer.listener_script(REPO_ROOT)
    xml = installer.task_document("pythonw.exe", installer.listener_arguments(script), script)
    assert "<ExecutionTimeLimit>PT0S</ExecutionTimeLimit>" in xml
    assert "<MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>" in xml


def test_the_status_pass_writes_the_file_its_installer_advertises():
    """Same shape as the prune: `workspace-status.py` writes no artifact of its own --
    it prints, and every other caller of it is a terminal. The wrapper is what gives the
    scheduled caller a file, so the claim here is about the label it is given."""
    installer = load_script("scripts/install-workspace-status.py")
    log_wrap = load_script("scripts/log-wrap.py")
    assert installer.ARTIFACT == f"logs/{log_wrap.slug(installer.LABEL)}.log"
    assert "--always" in installer.status_arguments(r"C:\py\pythonw.exe", root=Path(r"C:\ws"))


def test_the_status_pass_never_loses_the_flag_that_makes_it_reach_anyone():
    """`--notify` is the difference between this job and the two years of silence it
    replaces.

    Without it the pass runs daily, writes a log nobody has a reason to open, and reports
    a missing extension or a stranded checkout to exactly the audience it had when
    nothing ran it at all -- while `schtasks` says `Last Result: 0` throughout. The flag
    is one word in a tuple that reads like tidy-up bait, so it is asserted rather than
    trusted.
    """
    installer = load_script("scripts/install-workspace-status.py")
    assert "--notify" in installer.status_arguments(r"C:\py\pythonw.exe", root=Path(r"C:\ws"))


def test_the_status_pass_is_scheduled_by_a_trigger_that_has_a_next_run():
    """A logon-only task has no `Next Run Time`, and `schedule_health.problems` reads a
    job with no last run and no next run as "registered but has never run".

    So a logon trigger here would have the workspace reporter's own job reported as
    broken, by the reporter, from registration until the next logon. A `CalendarTrigger`
    always has a next run; `StartWhenAvailable` covers the laptop that was shut at 09:00.
    """
    installer = load_script("scripts/install-workspace-status.py")
    xml = installer.task_document(r"C:\py\pythonw.exe", "args", "09:00", root=Path(r"C:\ws"))
    assert "<CalendarTrigger>" in xml
    assert "<StartBoundary>2020-01-01T09:00:00</StartBoundary>" in xml
    assert "<LogonTrigger>" not in xml
    assert "<StartWhenAvailable>true</StartWhenAvailable>" in xml


def test_the_global_tools_pass_writes_the_file_its_installer_advertises():
    """This one writes its own artifact rather than being wrapped: the content that
    matters is not the captured stdout of an npm command but the rollback line for
    every version it moved, and that is a thing only the runner can render."""
    installer = load_script("scripts/install-global-tools.py")
    runner = load_script("scripts/global-tools.py")
    assert installer.ARTIFACT == runner.ARTIFACT.as_posix()


def test_the_machine_apps_pass_writes_the_file_its_installer_advertises():
    """Its own artifact for `global-tools.py`'s reason: the rollback line per move."""
    installer = load_script("scripts/install-machine-apps.py")
    runner = load_script("scripts/machine-apps.py")
    assert installer.ARTIFACT == runner.ARTIFACT.as_posix()


# --- an unattended job puts no window on the desktop ----------------------------
#
# `pythonw.exe` is what keeps the job itself from opening a console. What it does not do
# is stop Windows giving a brand new console **window** to every console child a
# console-less process spawns -- so suppressing the parent's window turns one window per
# fire into dozens of flickering ones unless each spawn says otherwise.
#
# That was fixed once, at the spawn sites in `sweep.py`, `worktree.py` and
# `worktree-guard.py`, and the check that pinned it looked at exactly those three files.
# The flicker came back anyway, from `git` spawned by `sync-devkit.py` on the nightly
# upgrade pass, because **the fix stopped at a process boundary the check could not
# see**: a job's reach is longer than the script the scheduler names. `upgrade-project.py`
# spawns `sync-devkit.py`, which spawns `git`; the flag on the first hop is even ignored,
# because the interpreter it launches is `pythonw.exe` and Windows drops
# `CREATE_NO_WINDOW` for a GUI-subsystem child.
#
# So the check now covers the reachable set rather than the named one, and `UNATTENDED`
# below is the list a new job has to join. Only the *outermost* spawn in each script
# needs the flag -- a window-less console is inherited -- but "outermost" is not a
# property a reader can check, so every spawn site carries it.
#
# Source-level, because the symptom exists only on a Windows desktop under a scheduler:
# there is no runtime assertion that would have caught either round of this, and both
# were reported by a human watching windows flash.

# Modules the scheduler can reach, and why each is here. The entry points are checked
# against the installers by `test_every_script_a_job_launches_is_covered`; the rest are
# reached from them and have to be listed, because no static check can follow a spawn
# into another interpreter.
UNATTENDED: dict[str, str] = {
    # entry points, named directly in an installer's argv
    "scripts/worktree.py": "devkit-worktree-reconcile runs it every 15 minutes",
    "scripts/release-pipeline.py": "devkit-release runs it nightly, behind --if-needed",
    "scripts/upgrade-project.py": "devkit-upgrade-projects runs it nightly",
    "scripts/docker-maint.py": "devkit-docker-prune and devkit-docker-stop-idle run it nightly",
    # No scheduler reaches this one today -- the nightly job that did was retired with
    # the reference checkout it merged, and the VS Code task that ran it from a
    # console-less extension host went with VS Code. It stays listed, window-less, so the
    # next console-less caller needs no fix.
    "scripts/git-merge-default.py": "no caller today; kept window-less for the next one",
    "scripts/global-tools.py": "devkit-global-tools runs it nightly",
    "scripts/machine-apps.py": "devkit-machine-apps runs it nightly; it spawns winget and docker",
    "scripts/rc-servers.py": "devkit-rc-servers runs it every 15 minutes",
    "scripts/rc_machine.py": "the tasklist, taskkill and server launch that pass makes",
    "scripts/reap-stale.py": "devkit-reap-stale runs it every 15 minutes",
    "scripts/reap_machine.py": "the process listing, tasklist and taskkill that pass makes",
    "scripts/msys_links.py": "the Git Bash `ps` that pass asks for the real parents",
    "scripts/session_trees.py": "the git, gh and compose down that pass makes per session tree",
    "scripts/devkit_dashboard.py": "the gateway wakes it on a request; it reads the scheduler",
    "scripts/schedule_health.py": "the schtasks the dashboard spawns every read, and the status pass",
    "scripts/project_tasks.py": "the fix pass reads each project's merged claim with git show",
    "scripts/workspace-status.py": "devkit-workspace-status runs it daily, and it spawns git",
    "scripts/fleet-audit.py": "devkit-fleet-audit runs it daily; it spawns tailscale, ssh and claude --bg",
    "scripts/fleet.py": "the tailscale and ssh fleet-audit.py gathers every PC through",
    "scripts/installers.py": "devkit-installers runs it daily and at logon; it spawns every installer",
    "scripts/fix-pass-watchdog.py": "devkit-fix-pass runs it every half hour; it spawns the pass",
    "scripts/fix-pass.py": "the watchdog spawns it every half hour, behind the workspace switch",
    "scripts/fix_trigger.py": "devkit-fix-trigger runs it every 2 minutes; it spawns gh and schtasks",
    "scripts/ship-pass.py": "devkit-ship runs it every 2 minutes; it spawns through ship_intent",
    "scripts/ship_intent.py": "the fixers, commit and push the pass makes per intent, and the runner it hands fix-prs.py",
    "scripts/fix-prs.py": "the worktree cut and the session the pass opens; spawns only through the runner it is handed",
    "scripts/gate_evidence.py": "the gh the pass reads every gate through",
    "scripts/broken_pr_menu.py": "the gh the pass scans every checkout through",
    "scripts/fix_release.py": "the release pipeline the pass starts detached when main owes a tag",
    "scripts/git_trust.py": "the git config --global safe.directory a dispatching pass adds",
    "scripts/log-wrap.py": "the wrapper nearly every job is launched through",
    "scripts/e2e-pass.py": "devkit-local-e2e runs it every half hour; it spawns each project's e2e.py",
    "scripts/after-merge-pass.py": "devkit-after-merge runs it every 5 min; it spawns queued commands",
    "scripts/host_resources.py": "devkit-resources runs it every 5 min; it spawns nothing",
    "scripts/secrets_sync.py": "devkit-secrets runs it every 10 min; it spawns ssh through fleet.spawn",
    "scripts/fleet_ssh.py": "the ssh-keygen, tailscale, whoami and icacls the pass's fleet join makes",
    "scripts/e2e.py": "the pass spawns devkit's own; it spawns pytest over the local tier",
    "scripts/tier-pass.py": "devkit-medium-tier runs it every 15 minutes; it spawns each suite",
    "scripts/disposable_tree.py": "the git worktree add and remove that pass makes per run",
    "scripts/collectors.py": "devkit-collectors runs it every 15 minutes; the dashboard asks it every read",
    "scripts/dashboards.py": "devkit-dashboards runs its gateway from logon; it spawns each dashboard",
    "scripts/update_coverage.py": "fix-pass.py imports it; its check's `--measure` spawns git and gh",
    "scripts/node_toolchain.py": "dashboards.py and worktree.py import it; it spawns `node --version`",
    "scripts/script_runs.py": "dashboards.py's gateway runs each project script's button through it",
    "scripts/detached.py": "the sessions devkit-after-merge opens run long commands through it",
    "scripts/collector_tasks.py": "the schtasks that pass makes, and each scheduled collector's fire",
    "scripts/tailnet_peers.py": "collectors.py's health check asks `tailscale status` through it",
    "scripts/collector_handoff.py": "the project's handoff command that pass asks and imports through",
    "scripts/docker_memory.py": "collectors.py imports it; its _spawn serves the by-hand report",
    "scripts/elevated_worker.py": "devkit-elevated runs the installed copy every 5 minutes",
    "scripts/elevated_request.py": "the schtasks query the fix pass asks after the worker with",
    # reached from `workspace-status.py --notify`, the one script that imports it; see
    # that flag's docstring.
    "scripts/notify.py": "the Windows PowerShell the status pass raises its toast through",
    "scripts/notify-listen.py": "devkit-notify runs it from logon; it toasts through notify.py",
    "scripts/resident.py": "dashboards.py and notify-listen.py supervise their job through it",
    # reached from an entry point
    "scripts/sweep.py": "the git and gh IO for reconcile and upgrade",
    "scripts/sync-devkit.py": "upgrade-project.py spawns it per project, once per pass",
    "scripts/policy_runtime.py": "upgrade-project.py runs its policy-reinstall rider once per pass",
    "scripts/release.py": "release-pipeline.py imports it for the version and bump helpers",
    "scripts/worktree_env.py": "worktree.py keeps its provisioned mark; upgrade-project.py its skip var",
    "scripts/harness_state.py": "the git skip-worktree the installers reach through the switch record",
    # `_core` and not the package: the split left `run_command` -- and `NO_WINDOW` with
    # it -- in exactly one module, and `branch`, `framework` and `dispatch` reach git
    # only through the injected runner. Naming the one file that spawns is the point of
    # this map, so it follows the spawn rather than the package.
    "scripts/git_policy/_core.py": "the single spawn point git-merge-default.py runs git through",
    "scripts/agent_clis.py": "global-tools.py runs the agent-CLI stage of every nightly pass",
    # not scheduled, but the same failure: an agent hook's parent is whatever launched
    # the agent, and an editor's extension host has no console either.
    "scripts/worktree-guard.py": "PreToolUse hook, parent may itself be console-less",
    "scripts/guard_probes.py": "the git the guard asks about a path, on every edit",
}

# A module in `UNATTENDED` that spawns nothing passes vacuously, so each one has to say
# which module does the spawning for it.
DELEGATES_ITS_SPAWNS: dict[str, str] = {
    "scripts/git-merge-default.py": "scripts/git_policy/_core.py",
    "scripts/worktree-guard.py": "scripts/guard_probes.py",
    "scripts/rc-servers.py": "scripts/rc_machine.py",
    "scripts/reap-stale.py": "scripts/reap_machine.py",
    "scripts/devkit_dashboard.py": "scripts/schedule_health.py",
    "scripts/fix-pass.py": "scripts/ship_intent.py",
    "scripts/fix-prs.py": "scripts/ship_intent.py",
    "scripts/ship-pass.py": "scripts/ship_intent.py",
    "scripts/gate_evidence.py": "scripts/sweep.py",
    "scripts/broken_pr_menu.py": "scripts/sweep.py",
    "scripts/session_trees.py": "scripts/sweep.py",
    "scripts/e2e-pass.py": "scripts/sweep.py",
    "scripts/e2e.py": "scripts/sweep.py",
    "scripts/after-merge-pass.py": "scripts/sweep.py",
    "scripts/tier-pass.py": "scripts/sweep.py",
    "scripts/disposable_tree.py": "scripts/sweep.py",
    "scripts/fix_trigger.py": "scripts/sweep.py",
    "scripts/notify-listen.py": "scripts/notify.py",
    "scripts/fleet-audit.py": "scripts/fleet.py",
    "scripts/secrets_sync.py": "scripts/fleet.py",
}

# An entry point a job launches that spawns nothing and delegates to no module that
# does: listed in `UNATTENDED` because the job runs it, and here so its empty scan is a
# claim someone wrote down rather than a pass by default. It leaves this map the moment
# it gains a spawn, which the test below enforces.
SPAWNS_NOTHING: dict[str, str] = {
    "scripts/host_resources.py": "reads memory through ctypes and disks through shutil",
}

SPAWN_ATTRS = frozenset({"run", "Popen", "call", "check_call", "check_output"})


def _is_subprocess(node: ast.expr) -> bool:
    """True for `subprocess` and for a qualified `<module>.subprocess`.

    `worktree-guard.py` reaches it as `worktree.subprocess.run`, having loaded the
    module by path -- which a check matching only a bare `subprocess.` would miss.
    """
    if isinstance(node, ast.Name):
        return node.id == "subprocess"
    return isinstance(node, ast.Attribute) and node.attr == "subprocess"


def spawn_sites(source: str) -> list[ast.Call]:
    """Every `subprocess.<spawn>(...)` call in `source`, however it is spelled."""
    return [
        node
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in SPAWN_ATTRS
        and _is_subprocess(node.func.value)
    ]


def names_the_no_window_flag(value: ast.expr) -> bool:
    """`NO_WINDOW`, `sweep.NO_WINDOW`, `worktree.sweep.NO_WINDOW` -- and not `0`.

    That the keyword was *present* used to be the whole assertion, which passes for
    `creationflags=0` and for any other flag someone reaches for. The keyword is not
    the property being claimed; the value is.
    """
    if isinstance(value, ast.Name):
        return value.id == "NO_WINDOW"
    if isinstance(value, ast.Attribute):
        return value.attr in {"NO_WINDOW", "CREATE_NO_WINDOW"}
    if isinstance(value, ast.BinOp) and isinstance(value.op, ast.BitOr):
        return names_the_no_window_flag(value.left) or names_the_no_window_flag(value.right)
    return False


@pytest.mark.parametrize("rel", sorted(UNATTENDED), ids=sorted(UNATTENDED))
def test_every_spawn_a_scheduled_job_can_reach_suppresses_its_console(rel):
    source = (REPO_ROOT / rel).read_text(encoding="utf-8")
    sites = spawn_sites(source)
    assert not (sites and rel in SPAWNS_NOTHING), (
        f"{rel} spawns now: take it out of SPAWNS_NOTHING, so this test checks its spawns."
    )
    if not sites:
        assert rel in DELEGATES_ITS_SPAWNS or rel in SPAWNS_NOTHING, (
            f"{rel} spawns nothing, so this test passes without checking anything. "
            f"Either it gained a spawn that this scan cannot see, or it belongs in "
            f"DELEGATES_ITS_SPAWNS naming the module that spawns for it, or in "
            f"SPAWNS_NOTHING saying why a job's entry point needs no spawn at all."
        )
        return
    for site in sites:
        flag = next((kw.value for kw in site.keywords if kw.arg == "creationflags"), None)
        assert flag is not None, (
            f"{rel}:{site.lineno} spawns a process without creationflags. Under "
            f"pythonw.exe this opens a console window; pass creationflags=NO_WINDOW."
        )
        assert names_the_no_window_flag(flag), (
            f"{rel}:{site.lineno} passes creationflags, but the value is not a "
            f"NO_WINDOW constant. The keyword was the whole of this check once, which "
            f"makes creationflags=0 -- or any other flag -- pass it."
        )


def test_the_delegation_note_names_a_module_that_really_does_spawn():
    """Otherwise the exemption is just a way to opt out of the check."""
    for rel, delegate in DELEGATES_ITS_SPAWNS.items():
        assert delegate in UNATTENDED, f"{rel} delegates to {delegate}, which is unchecked"
        assert spawn_sites((REPO_ROOT / delegate).read_text(encoding="utf-8")), (
            f"{rel} names {delegate} as its spawner, but {delegate} spawns nothing"
        )


# --- and the flag does not cost the job its artifact ---------------------------
#
# The other half of `NO_WINDOW`, which is easy to ship without noticing: the flag gives
# the child a console of its own, and a child that captures nothing writes to *that*
# console instead of to the handles it inherited. Every spawn the reconcile pass makes
# captures, so this never bit -- but `docker-maint.py` streams, and flagging it without
# naming the streams would have replaced a flickering window with a prune log that says
# `# exit: 0` and nothing else.

docker_maint = load_script("scripts/docker-maint.py")


def test_the_streams_are_named_when_there_is_something_to_name(tmp_path, monkeypatch):
    handle = (tmp_path / "out.txt").open("w", encoding="utf-8")
    monkeypatch.setattr(docker_maint.sys, "stdout", handle)
    monkeypatch.setattr(docker_maint.sys, "stderr", handle)
    try:
        assert docker_maint.inherited_streams() == {"stdout": handle, "stderr": handle}
    finally:
        handle.close()


def test_a_stream_with_no_file_descriptor_is_left_to_inherit(monkeypatch):
    """None under a bare `pythonw.exe`, and a capture object under pytest. Both mean
    there is nothing to hand down, and passing them to `subprocess` would raise."""

    class Captured:
        def fileno(self):
            raise OSError("not a real descriptor")

    monkeypatch.setattr(docker_maint.sys, "stdout", None)
    monkeypatch.setattr(docker_maint.sys, "stderr", Captured())
    assert docker_maint.inherited_streams() == {}


@pytest.mark.skipif(os.name != "nt", reason="CREATE_NO_WINDOW exists only on Windows")
def test_a_window_less_child_still_reports_to_the_caller(tmp_path, monkeypatch):
    """The regression itself, run rather than read: a real flagged child, and its output
    has to arrive. Drop `inherited_streams()` from `run` and this goes empty.

    The marker is built by the child and differs in case from anything in the command,
    because `run` echoes the command it is about to run into the same stream -- an
    assertion on a literal the argv also contains passes on the echo alone, which is
    what the first draft of this test did.
    """
    path = tmp_path / "run.txt"
    with path.open("w", encoding="utf-8") as handle:
        monkeypatch.setattr(docker_maint.sys, "stdout", handle)
        monkeypatch.setattr(docker_maint.sys, "stderr", handle)
        code = docker_maint.run([sys.executable, "-c", "print('the child spoke'.upper())"])
    assert code == 0
    assert "THE CHILD SPOKE" in path.read_text(encoding="utf-8")


def script_literals(source: str) -> list[str]:
    """Every `*.py` filename an installer names *in code*, docstrings excluded.

    The exclusion is what makes this usable rather than noisy: an installer's prose
    names sibling scripts freely -- `install-docker-prune.py` explains itself by
    reference to `scripts/devkit_schtasks.py`, which it imports and never launches. A
    plain text scan reads that as a launch and demands console suppression from a module
    that runs at install time, in a terminal someone is looking at.
    """
    tree = ast.parse(source)
    docstrings = set()
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if not isinstance(body, list) or not body:
            continue
        first = body[0]
        if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
            if isinstance(first.value.value, str):
                docstrings.add(id(first.value))
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.endswith(".py")
        and id(node) not in docstrings
    ]


@pytest.mark.parametrize(("name", "module"), JOBS, ids=IDS)
def test_every_script_a_job_launches_is_covered(name, module):
    """The half that closes the loop: a new job cannot be registered against a script
    nobody checked. Read off the installer rather than a list here, for the same reason
    the rest of this file is -- a list is what went stale."""
    source = (REPO_ROOT / "scripts" / name).read_text(encoding="utf-8")
    for literal in script_literals(source):
        rel = f"scripts/{Path(literal).name}"
        if not (REPO_ROOT / rel).is_file():
            continue
        assert rel in UNATTENDED, (
            f"{name} launches {rel}, which is not in UNATTENDED. Every script a "
            f"scheduled job runs has to suppress the console windows of what it spawns."
        )


# --- the flag is half of it: the interpreter is the other half -------------------
#
# `CREATE_NO_WINDOW` was on every spawn in the reachable set above, and a window still
# appeared nightly for about sixteen seconds. The reason is a Windows rule the flag's
# own name hides: **it is ignored for a GUI-subsystem child.** `pythonw.exe` has no
# console to suppress, so passing the flag alongside it is a no-op, and the child is
# left console-*less* -- which is the exact condition that makes Windows allocate a
# fresh visible console for each of *its* children.
#
# So a job that spawns `sys.executable` propagates console-lessness instead of stopping
# it, and the window opens one hop further down, where nothing is looking. Measured on
# this workstation, under `pythonw.exe`, with the flag set on both spawns:
#
#     sys.executable -m venv X   -> rc 0 in 16.5s, and a console window for the
#                                   `ensurepip` that `venv` re-spawns
#     python.exe     -m venv Y   -> rc 0 in 11.7s, no window
#
# `console_python()` is that second spelling, and pairing it with the flag is what
# actually suppresses the subtree: a console child spawned with `CREATE_NO_WINDOW` gets
# a real console that is merely hidden, and every descendant inherits it.
#
# Hence a blanket ban rather than a spawn-argv scan. `git_policy` builds its argv in a
# helper and spawns it three functions away through an injected `runner`; a check that
# looked only at spawn sites would have read that as clean. The interpreter is not
# allowed into these modules at all, except inside the function whose job is to convert
# it.

CONSOLE_HELPERS = frozenset({"console_python", "console"})


def interpreter_sites(source: str) -> list[int]:
    """Lines naming `sys.executable`, outside the helper that exists to replace it.

    Attribute nodes only, so the prose above and every docstring that explains the rule
    are invisible to it -- `script_literals` had to learn the same lesson.
    """
    tree = ast.parse(source)
    exempt: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in CONSOLE_HELPERS:
            exempt.update(id(child) for child in ast.walk(node))
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and node.attr in {"executable", "_base_executable"}
        and isinstance(node.value, ast.Name)
        and node.value.id == "sys"
        and id(node) not in exempt
    ]


@pytest.mark.parametrize("rel", sorted(UNATTENDED), ids=sorted(UNATTENDED))
def test_no_scheduled_job_spawns_the_interpreter_that_is_running_it(rel):
    lines = interpreter_sites((REPO_ROOT / rel).read_text(encoding="utf-8"))
    assert not lines, (
        f"{rel}:{lines} names sys.executable. Under a scheduled job that is "
        f"pythonw.exe, and CREATE_NO_WINDOW is ignored for a GUI-subsystem child -- so "
        f"the child is left with no console and Windows gives each of its own children "
        f"a visible one. Spawn console_python() with creationflags=NO_WINDOW instead; "
        f"both, since neither alone suppresses the window."
    )


def modules_defining_a_console_helper() -> list[str]:
    """Found rather than listed, for the reason the rest of this file is."""
    return [
        rel
        for rel in sorted(UNATTENDED)
        if "def console_python(" in (REPO_ROOT / rel).read_text(encoding="utf-8")
    ]


HELPER_MODULES = modules_defining_a_console_helper()


def test_the_helper_exists_somewhere_to_be_checked():
    """The ban above is satisfiable by deleting every spawn, which would pass this file
    and break the jobs. Something has to still own the conversion."""
    assert "scripts/sweep.py" in HELPER_MODULES, (
        f"no module in UNATTENDED defines console_python(); found {HELPER_MODULES}"
    )


@pytest.fixture
def two_interpreters(tmp_path):
    """A directory holding both spellings, as a real Python install does."""
    console = tmp_path / "python.exe"
    gui = tmp_path / "pythonw.exe"
    console.write_text("", encoding="utf-8")
    gui.write_text("", encoding="utf-8")
    return console, gui


@pytest.mark.parametrize("rel", HELPER_MODULES, ids=HELPER_MODULES)
def test_the_helper_returns_the_console_twin_under_a_scheduled_job(
    rel, two_interpreters, monkeypatch
):
    console, gui = two_interpreters
    module = load_script(rel)
    monkeypatch.setattr(module.sys, "executable", str(gui))
    assert module.console_python() == str(console)


@pytest.mark.parametrize("rel", HELPER_MODULES, ids=HELPER_MODULES)
def test_the_helper_is_the_identity_when_there_is_already_a_console(
    rel, two_interpreters, monkeypatch
):
    """Every interactive caller, every POSIX machine, and this test run itself."""
    console, _gui = two_interpreters
    module = load_script(rel)
    monkeypatch.setattr(module.sys, "executable", str(console))
    assert module.console_python() == str(console)


@pytest.mark.parametrize("rel", HELPER_MODULES, ids=HELPER_MODULES)
def test_the_helper_falls_back_rather_than_raising_when_there_is_no_twin(
    rel, tmp_path, monkeypatch
):
    """An embedded install can ship `pythonw.exe` alone. A hook that raised here would
    fail the edit it was gating, which is a worse outcome than a window."""
    gui = tmp_path / "pythonw.exe"
    gui.write_text("", encoding="utf-8")
    module = load_script(rel)
    monkeypatch.setattr(module.sys, "executable", str(gui))
    assert module.console_python() == str(gui)


# --- and the task's own <Command> is an interpreter, not a stub for one ---------
#
# Everything above this line checks a *name*: that the file chosen is called
# `pythonw.exe`, that no spawn names `sys.executable`, that the wrapped half is the
# console twin. All of it passed while `devkit-global-tools` opened a window on every
# fire, because inside a virtualenv `pythonw.exe` is not an interpreter -- it is a stub
# deferring to the base install named in `pyvenv.cfg`, and uv builds that stub as a
# trampoline which *spawns* the base as a child. A console child of a console-less
# scheduled task is exactly what Windows hands a brand new visible console to.
#
# So this is the one check in this file with a filesystem under it. A source scan cannot
# tell a trampoline from an interpreter; only a layout on disk can.

WINDOWLESS_HELPERS = ("windowless", "windowless_python")


def windowless_resolvers() -> list[tuple[str, object]]:
    """Each job installer's resolver for the task's own `<Command>`, found not listed.

    A seventh installer that grows a private copy of the two-line version joins this
    check by existing, which is the whole point: six of them did, and all six were wrong
    in the same way.
    """
    found = []
    for name, module in JOBS:
        for attr in WINDOWLESS_HELPERS:
            resolver = getattr(module, attr, None)
            if callable(resolver):
                found.append((name, resolver))
                break
    return found


RESOLVERS = windowless_resolvers()
RESOLVER_IDS = [name for name, _resolver in RESOLVERS]


def test_every_job_has_a_resolver_for_its_own_command():
    assert len(RESOLVERS) == len(JOBS), (
        f"{sorted(set(IDS) - set(RESOLVER_IDS))} define none of {WINDOWLESS_HELPERS}, so "
        f"nothing here checks what interpreter their task is registered against"
    )


@pytest.fixture
def uv_style_venv(tmp_path):
    """A virtualenv's `Scripts/`, beside the base install its `pyvenv.cfg` names.

    Both spellings exist in both directories, which is the shape that made this
    invisible: resolving `pythonw.exe` beside the interpreter finds a real file with
    exactly the right name, and every guard that checked the name was satisfied.
    """
    base = tmp_path / "base"
    scripts = tmp_path / "venv" / "Scripts"
    base.mkdir()
    scripts.mkdir(parents=True)
    for directory in (base, scripts):
        for stem in ("python.exe", "pythonw.exe"):
            (directory / stem).write_text("", encoding="utf-8")
    (tmp_path / "venv" / "pyvenv.cfg").write_text(
        f"home = {base}\nuv = 0.11.29\ninclude-system-site-packages = false\n",
        encoding="utf-8",
    )
    return scripts / "python.exe", base / "pythonw.exe"


@pytest.mark.parametrize(("name", "resolve"), RESOLVERS, ids=RESOLVER_IDS)
def test_a_job_registered_from_a_virtualenv_runs_the_base_interpreter(name, resolve, uv_style_venv):
    venv_python, base_gui = uv_style_venv
    assert resolve(str(venv_python)) == str(base_gui), (
        f"{name} would register the venv's own pythonw.exe. Under uv that is a "
        f"trampoline that spawns the base interpreter as a child, and Windows gives the "
        f"child of a console-less task a visible console -- so the task is GUI-subsystem, "
        f"the file is named right, and a window opens anyway. Resolve through "
        f"devkit_schtasks.windowless, which reads pyvenv.cfg."
    )


@pytest.mark.parametrize(("name", "resolve"), RESOLVERS, ids=RESOLVER_IDS)
def test_a_job_registered_from_a_real_install_takes_the_twin_beside_it(
    name, resolve, two_interpreters
):
    """The reversion check for the paragraph above: escaping a venv must not cost the
    ordinary case, which is every job installed from a system Python."""
    console, gui = two_interpreters
    assert resolve(str(console)) == str(gui)


@pytest.mark.parametrize(("name", "resolve"), RESOLVERS, ids=RESOLVER_IDS)
def test_a_job_falls_back_rather_than_raising_when_there_is_no_windowless_twin(
    name, resolve, tmp_path
):
    """POSIX, and any layout shipping `python.exe` alone. An installer that raised here
    would leave the machine with no scheduled job at all, which is worse than a window."""
    console = tmp_path / "python.exe"
    console.write_text("", encoding="utf-8")
    assert resolve(str(console)) == str(console)


# `os.system` and friends take no `creationflags` at all, so a job that reaches for one
# has no way to satisfy the check above -- and the failure would be the same window.

CANNOT_BE_FLAGGED = {
    ("os", "system"),
    ("os", "popen"),
    ("subprocess", "getoutput"),
    ("subprocess", "getstatusoutput"),
}


@pytest.mark.parametrize("rel", sorted(UNATTENDED), ids=sorted(UNATTENDED))
def test_no_scheduled_job_uses_a_spawn_that_cannot_be_flagged(rel):
    tree = ast.parse((REPO_ROOT / rel).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        value = node.func.value
        module = value.id if isinstance(value, ast.Name) else getattr(value, "attr", "")
        assert (module, node.func.attr) not in CANNOT_BE_FLAGGED, (
            f"{rel}:{node.lineno} calls {module}.{node.func.attr}, which accepts no "
            f"creationflags. Use subprocess.run(..., creationflags=NO_WINDOW)."
        )


# --- and the interpreter the wrapper is handed is a console one -----------------
#
# Three jobs are launched as `pythonw.exe log-wrap.py --always <label> -- <python>
# <script> ...`, so there are two interpreters in one command line and they are not the
# same one. The outer must be windowless -- it is the job, and its console would be the
# window. The inner must not be: `log-wrap.py` spawns it with `CREATE_NO_WINDOW`, which
# the paragraph above explains is ignored for a GUI child, so a `pythonw.exe` there
# hands every `docker` and every `git` below it a visible console.
#
# This is the pair the instruction tier had backwards -- `scripts/CLAUDE.md` said to
# keep the inner interpreter windowless too -- so it is asserted rather than written
# down.


def wrapped_jobs() -> list[tuple[str, object]]:
    """Job installers whose argv nests `log-wrap.py`, found from the argv itself."""
    found = []
    for name, module in JOBS:
        source = (REPO_ROOT / "scripts" / name).read_text(encoding="utf-8")
        if "log-wrap.py" in script_literals(source):
            found.append((name, module))
    return found


WRAPPED = wrapped_jobs()
WRAPPED_IDS = [name for name, _module in WRAPPED]


def arguments_builder(name, module):
    builders = sorted(attr for attr in dir(module) if attr.endswith("_arguments"))
    assert len(builders) == 1, f"{name} has {builders}; expected exactly one argv builder"
    return getattr(module, builders[0])


def test_the_jobs_that_go_through_the_wrapper_are_still_found():
    assert WRAPPED_IDS, "no wrapped job installers found; this suite passes vacuously"


@pytest.mark.parametrize(("name", "module"), WRAPPED, ids=WRAPPED_IDS)
def test_the_wrapped_command_names_a_console_interpreter(name, module, two_interpreters):
    """Hand the builder the *task's own* windowless interpreter -- what `main` has in
    hand -- and the command it wraps must still come out console-subsystem."""
    console, gui = two_interpreters
    arguments = arguments_builder(name, module)(str(gui), root=REPO_ROOT)
    assert "pythonw.exe" not in arguments, (
        f"{name} wraps a command that runs under pythonw.exe. CREATE_NO_WINDOW is "
        f"ignored for it, so everything the wrapped script spawns opens a window."
    )
    assert str(console) in arguments


@pytest.mark.parametrize(("name", "module"), WRAPPED, ids=WRAPPED_IDS)
def test_the_task_itself_still_runs_windowless(name, module, two_interpreters):
    """The other half of the pair, and the reason it is asserted beside its opposite:
    `console` and `windowless` are inverses, and swapping them is silent."""
    console, gui = two_interpreters
    assert module.windowless(str(console)) == str(gui)
    assert module.console(str(gui)) == str(console)


# --- a module reached by an import is reached by the job ------------------------
#
# `UNATTENDED` is a hand-written list of what a job can reach, and the failure it was
# written for is a hand-written list going stale. An import edge is the one part of the
# reachable set that *can* be followed statically, so it is followed here: a helper
# module that gains a spawn joins the check by being imported, not by being remembered.

IMPORTED_NOT_ENTERED: dict[str, str] = {
    "scripts/devkit_project.py": (
        "imported for known_projects and the action table; its only spawn is the "
        "`--project` dispatcher inside main(), which no job calls"
    ),
}


def local_imports(source: str, available: set[str]) -> set[str]:
    """Sibling `scripts/*.py` modules imported by `source`."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            found.add(node.module.split(".")[0])
    return found & available


def import_closure() -> set[str]:
    """Every `scripts/*.py` reachable from `UNATTENDED` by import, transitively."""
    available = {path.stem: path for path in (REPO_ROOT / "scripts").glob("*.py")}
    seen: set[str] = set()
    queue = [Path(rel).stem for rel in UNATTENDED]
    while queue:
        stem = queue.pop()
        if stem in seen or stem not in available:
            continue
        seen.add(stem)
        source = available[stem].read_text(encoding="utf-8")
        queue.extend(local_imports(source, set(available)))
    return {f"scripts/{stem}.py" for stem in seen}


def spawns_outside_main(rel: str) -> list[int]:
    """Spawn sites in `rel` that are not lexically inside its `main()`.

    The exemption an `IMPORTED_NOT_ENTERED` entry claims is precisely this: the module
    is imported for a helper, and the code that spawns is the command-line entry point
    nothing imports its way into. A spawn anywhere else is reachable and has to carry
    the flag like any other.
    """
    tree = ast.parse((REPO_ROOT / rel).read_text(encoding="utf-8"))
    entry: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "main":
            entry.update(id(child) for child in ast.walk(node))
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in SPAWN_ATTRS
        and _is_subprocess(node.func.value)
        and id(node) not in entry
    ]


def test_every_module_a_job_imports_is_checked_or_spawns_nothing():
    for rel in sorted(import_closure() - set(UNATTENDED)):
        outside = spawns_outside_main(rel)
        if not outside and rel not in IMPORTED_NOT_ENTERED:
            continue  # nothing to suppress, so nothing to declare
        assert rel in IMPORTED_NOT_ENTERED, (
            f"{rel} is imported by a scheduled job and spawns at {outside}. Add it to "
            f"UNATTENDED so its spawns are checked, or -- if the spawns are only in "
            f"its own main() -- to IMPORTED_NOT_ENTERED with the reason."
        )
        assert not outside, (
            f"{rel} is exempt as main()-only, but spawns at {outside} outside main(). "
            f"Those are reachable from a job; move it into UNATTENDED."
        )


def _is_std_stream(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr in ("stdout", "stderr")
        and isinstance(node.value, ast.Name)
        and node.value.id == "sys"
    )


def unguarded_stream_calls(source: str) -> list[int]:
    """Lines calling a method on `sys.stdout`/`sys.stderr` outside an `if` that tests it."""
    tree = ast.parse(source)
    guarded: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and any(_is_std_stream(n) for n in ast.walk(node.test)):
            guarded.update(id(child) for part in node.body for child in ast.walk(part))
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and _is_std_stream(node.func.value)
        and id(node) not in guarded
    ]


# A guard the check cannot see because it runs through a name, declared with its reason.
STREAM_GUARDED_ELSEWHERE: dict[str, str] = {
    "scripts/git_policy/_core.py": (
        "fileno() only under `if passthrough`, which is inheritable_streams() -- False "
        "when either stream is None"
    ),
}


def test_no_module_a_job_reaches_writes_to_a_stream_pythonw_leaves_none():
    """`sys.stdout` is None under `pythonw.exe`, so `sys.stdout.write` raises where
    `print` does nothing. The scheduled pass crashed on every background dispatch that
    way (`agent_tabs.launch_background`, 2026-09-27), filed as a session that "never
    started" -- the third module after `log-wrap.py` and `docker-maint.py`."""
    for rel in sorted(import_closure() | set(UNATTENDED)):
        lines = unguarded_stream_calls((REPO_ROOT / rel).read_text(encoding="utf-8"))
        if rel in STREAM_GUARDED_ELSEWHERE:
            assert lines, f"{rel} is exempt but calls no stream directly any more"
            continue
        assert not lines, (
            f"{rel} calls sys.stdout/sys.stderr directly at {lines}, and a scheduled job "
            f"reaches it under pythonw.exe, where both are None. Use print(), or test the "
            f"stream first."
        )


def test_a_stream_call_is_guarded_only_by_an_if_that_tests_the_stream():
    assert unguarded_stream_calls("import sys\nsys.stdout.write('x')\n") == [2]
    guarded = "import sys\nif hasattr(sys.stdout, 'reconfigure'):\n    sys.stdout.reconfigure()\n"
    assert unguarded_stream_calls(guarded) == []
    assert unguarded_stream_calls("import sys\nprint('x', file=sys.stderr)\n") == []


# --- a spawn handed over as a value is a spawn ---------------------------------
#
# Every scan above finds a spawn by its *call*, `subprocess.run(...)`. The window came
# back on 2026-09-28 through one that is never called by that name: `temproot_wiring.wire`
# takes `runner=subprocess.run` and calls `runner([uv, "lock"], ...)`, so the module read
# as spawning nothing, and `upgrade-project.py` opened a Windows Terminal window per
# project it wired. Caught by a human again, then reproduced by firing the task under a
# window watcher. Thirteen other defaults in the same reach had the same shape.
#
# A call-site flag cannot fix it either -- `ship_intent.run_quiet`, the runner the fix
# pass injects, sets `creationflags` itself and would get it twice. So the default is
# what is held: a job's reach never holds a raw spawn as a value, only
# `sweep.run_windowless` (or the standalone twin in `worktree_env` or `harness_state`),
# which ORs the flag in.


def spawn_references(source: str) -> list[int]:
    """Lines naming `subprocess.<spawn>` as a value rather than calling it, or as a type."""
    tree = ast.parse(source)
    called = {id(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
    typed = {id(part) for annotation in _annotations(tree) for part in ast.walk(annotation)}
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and node.attr in SPAWN_ATTRS
        and _is_subprocess(node.value)
        and id(node) not in called
        and id(node) not in typed
    ]


def _annotations(tree: ast.AST) -> list[ast.expr]:
    """Every annotation in `tree`: a parameter's, a return's, an annotated assignment's."""
    found: list[ast.expr | None] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.arg):
            found.append(node.annotation)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            found.append(node.returns)
        elif isinstance(node, ast.AnnAssign):
            found.append(node.annotation)
    return [annotation for annotation in found if annotation is not None]


def test_a_spawn_passed_by_reference_is_found():
    assert spawn_references(
        "import subprocess\ndef f(runner=subprocess.run):\n    runner([])\n"
    ) == [2]
    assert spawn_references("import subprocess\nsubprocess.run([], creationflags=1)\n") == []
    assert spawn_references("import subprocess\nr = subprocess.Popen\n") == [2]


def test_a_spawn_named_as_a_type_is_not_handed_out():
    """`ship_intent._end_tree(process: subprocess.Popen)` read as a raw spawn: a type
    annotation names the class, and nothing can call it through the annotation."""
    source = (
        "import subprocess\n"
        "def f(p: subprocess.Popen, r=subprocess.run) -> subprocess.Popen:\n"
        "    q: subprocess.Popen = p\n"
    )
    assert spawn_references(source) == [2]
    # The default beside an annotation is still a value; a string annotation is no node.
    source = (
        "import subprocess\n"
        "async def f(p: subprocess.Popen, q: 'x' = None) -> subprocess.Popen:\n"
        "    return p\n"
        "def g(runner: subprocess.Popen = subprocess.Popen): ...\n"
    )
    assert spawn_references(source) == [4]


def test_no_module_a_job_reaches_hands_out_a_raw_spawn():
    for rel in sorted(import_closure() | set(UNATTENDED)):
        lines = spawn_references((REPO_ROOT / rel).read_text(encoding="utf-8"))
        assert not lines, (
            f"{rel} holds subprocess's spawn as a value at {lines} -- a runner default, "
            f"most likely -- and a scheduled job reaches it, so whatever calls it opens a "
            f"console window under pythonw.exe. Default to sweep.run_windowless instead."
        )


@pytest.mark.parametrize(
    "module_path", ["scripts/sweep.py", "scripts/worktree_env.py", "scripts/harness_state.py"]
)
def test_the_windowless_runner_forces_the_flag_and_keeps_the_callers(module_path, monkeypatch):
    module = load_script(module_path)
    seen: dict = {}

    def fake_run(*args, **kwargs):
        seen.update(kwargs, args=args)
        return "done"

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    monkeypatch.setattr(module, "NO_WINDOW", 0x08000000)
    assert module.run_windowless(["git"], cwd="x") == "done"
    assert seen == {"args": (["git"],), "cwd": "x", "creationflags": 0x08000000}
    # A runner handed an explicit flag -- `box_teardown` passes its own -- keeps it.
    module.run_windowless(["git"], creationflags=0x200)
    assert seen["creationflags"] == 0x08000200


def test_the_import_exemptions_are_not_stale():
    """A module that stopped being imported, or stopped spawning, keeps an exemption
    that reads as a decision someone made about today's code."""
    closure = import_closure()
    for rel in IMPORTED_NOT_ENTERED:
        assert rel in closure, f"{rel} is exempt but no job imports it any more"
        assert rel not in UNATTENDED, f"{rel} is both exempt and checked"
        assert spawn_sites((REPO_ROOT / rel).read_text(encoding="utf-8")), (
            f"{rel} is exempt as main()-only, but no longer spawns anything at all"
        )


# --- the jobs tier's standing instruction ---------------------------------------
#
# `harness-switch.py --off jobs` stands the branch-delivery tier down and records the
# whole group, so the record outlives the question of which tasks existed at the time.
# That is only worth anything if the installers read it: the failure it exists to stop
# is an operator standing the tier down, installing one of its jobs later, and getting
# back a task that opens PRs or cuts releases while `--status` still says the tier is
# off. Asserted from the installers rather than from a list here, so a fourth
# branch-delivery job fails this file rather than shipping the gap.


def branch_delivery_installers() -> list[tuple[str, object]]:
    """The subset of `JOBS` whose task `harness-switch.py --off jobs` stands down.

    `getattr` rather than `mod.TASK_NAME` for `scheduled_installers`' reason: these are
    modules loaded by path, so they are `object` to a type checker and every attribute
    on one has to be reached the same way.
    """
    switch = load_script("scripts/harness-switch.py")
    delivery = set(switch.BRANCH_DELIVERY_JOBS)
    return [(name, mod) for name, mod in JOBS if getattr(mod, "TASK_NAME", "") in delivery]


def test_every_branch_delivery_job_has_an_installer_here():
    """The switch names three tasks; a name with no installer is a task nobody can
    stand back up, and one this contract would silently skip."""
    switch = load_script("scripts/harness-switch.py")
    covered = {module.TASK_NAME for _name, module in branch_delivery_installers()}
    assert covered == set(switch.BRANCH_DELIVERY_JOBS)


def test_the_elevated_worker_writes_the_file_its_installer_advertises():
    """Under `HOME`, the folder the worker may write in; slashed, as `ARTIFACTS` is."""
    installer = load_script("scripts/install-elevated-worker.py")
    runner = load_script("scripts/elevated_worker.py")
    assert installer.ARTIFACT == "/".join([*runner.HOME.split("\\"), runner.LOG_NAME])


def test_the_collectors_pass_writes_the_file_its_installer_advertises():
    """Same shape as the rc pass: a line per collector, which only the runner can render."""
    installer = load_script("scripts/install-collectors.py")
    runner = load_script("scripts/collectors.py")
    assert installer.ARTIFACT == runner.ARTIFACT.as_posix()


def test_the_scheduled_collectors_pass_never_loses_the_mode_that_makes_it_act():
    """`collectors.py` defaults to read-only `status`; without `maintain` the task would
    fire every 15 minutes and start nothing."""
    installer = load_script("scripts/install-collectors.py")
    assert " maintain" in installer.collectors_arguments(installer.collectors_script())


def test_the_installers_pass_writes_the_file_its_installer_advertises():
    """Same shape as the rc and reap passes: a line per installer, which only the runner
    can render, so it writes its own artifact rather than being wrapped."""
    installer = load_script("scripts/install-installers-schedule.py")
    runner = load_script("scripts/installers.py")
    assert installer.ARTIFACT == runner.ARTIFACT.as_posix()


def test_the_scheduled_installers_pass_never_loses_the_mode_that_makes_it_act():
    """`installers.py`'s default mode is `status`, read-only by design, for the reason
    `rc-servers.py`'s is: a task that lost the word would fire daily and repair nothing."""
    installer = load_script("scripts/install-installers-schedule.py")
    assert "maintain" in installer.schedule_for(root=REPO_ROOT).command


# Every job installer, not only the three delivery ones, consults the ledger: that is
# `tests/test_installer_contract.py`'s `test_every_job_installer_consults_the_ledger`,
# since `--off --job` can stand any of them down by name.


def test_a_stood_down_job_is_registered_disabled(monkeypatch):
    """End to end through the real document builder: with the tier down, the task the
    installer would register carries `<Enabled>false</Enabled>`."""
    harness_state = load_script("scripts/harness_state.py")
    installer = load_script("scripts/install-reconcile-task.py")
    monkeypatch.setattr(
        harness_state, "stood_down", lambda *_a, **_k: frozenset({installer.TASK_NAME})
    )
    monkeypatch.setattr(installer, "harness_state", harness_state)
    body = installer.task_document(r"C:\py\pythonw.exe", "worktree.py reconcile", 15)
    assert "<Enabled>false</Enabled>" in body[body.index("<Settings>") :]


def test_an_ordinary_install_is_enabled(monkeypatch):
    harness_state = load_script("scripts/harness_state.py")
    installer = load_script("scripts/install-reconcile-task.py")
    monkeypatch.setattr(harness_state, "stood_down", lambda *_a, **_k: frozenset())
    monkeypatch.setattr(installer, "harness_state", harness_state)
    body = installer.task_document(r"C:\py\pythonw.exe", "worktree.py reconcile", 15)
    assert "<Enabled>true</Enabled>" in body[body.index("<Settings>") :]
