#!/usr/bin/env python3
"""Reap what agent sessions leave behind: idle phone sessions, stray servers, orphaned
dev servers, and session worktrees whose PR has merged.

The job this exists because of, from a 16 GB desktop on 2026-09-07: seven agents were
working and the machine was paging. Eleven of the twenty-one gigabytes the agents owned
were not theirs -- five Remote Control sessions nobody had touched since breakfast, six
`remote-control` servers where three were configured, and four `vite` servers from
agent runs two days earlier. Nothing on the machine had the job of noticing any of it.
`reap_machine` names the three kinds and the test each one gets; this is the pass that
applies them, and the only one of the two the scheduler names. `session_trees` owns the
fourth kind, a `.claude/worktrees` tree -- and the stack it started -- left standing
after its PR merged. `idle_chrome` owns the one kind no agent left: a Chrome still running
after its last window closed.

**Read-only by default, and the record outlives the pass.** `status` reports every
finding with its verdict and touches nothing; `reap` and `maintain` act. The artifact
`logs/reap-stale.log` is rewritten every fire so its mtime says the job is alive, and
every process actually stopped is also appended to `logs/reap-stale.history.log`, which
is never rewritten -- fifteen minutes later the artifact describes a quiet machine, and
"what killed my dev server at 15:40" needs an answer that is still there at 16:00.

**Nothing here touches a session a person is in.** An interactive `claude` has no
`--sdk-url` and is never a candidate; a spawned session whose transcript moved inside
`sessionIdleMinutes` is kept; a server the state file knows is `rc-servers.py`'s to
restart, not this job's to stop; a dev server whose ancestry reaches a living editor,
terminal or agent is owned however old it is. The settings live beside
`devkit.remoteControl` in devkit's `projects.toml`, unset there today:

    [settings."devkit.reapStale"]
    sessionIdleMinutes = 120
    devServers = true
    dockerClis = true
    idleChrome = true

Stdlib only, and every decision is an importable function tested in
`tests/test_reap_stale.py`.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import re
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import elevated_writes
import idle_chrome
import project_registry
import rc_config
import rc_machine
import reap_machine
import session_trees
import sweep

REPO_ROOT = Path(__file__).resolve().parents[1]

# Rewritten every pass; its mtime is the liveness signal `tests/test_scheduled_jobs.py`
# exists for. `install-reap-schedule.py` advertises the same path to `schedule_health`.
ARTIFACT = Path("logs/reap-stale.log")

# Append-only, one line per process stopped. Never rewritten, for the docstring's reason.
HISTORY = Path("logs/reap-stale.history.log")

# Where `rc-servers.py` records the servers it started; a named server absent from it is
# a stray. Read, never written -- that file is the other job's.
RC_STATE = Path("logs/rc-servers.state.json")

SETTING = "devkit.reapStale"

# Two hours. A phone conversation that has been silent that long is one the person has
# put down; the transcript survives the process and `claude --resume` brings it back.
# Longer than `rc_config.DEFAULT_IDLE_MINUTES` by design -- that one gates a *restart*
# that resumes every session, this one gates a stop that does not.
DEFAULT_SESSION_IDLE_MINUTES = 120

# Each way a pass fails, as a marker its line carries and the kind `cause_line` names it
# by; `session_trees` owns the kinds of its own removals. First marker wins per line.
NO_TABLE = "the process table could not be read"
STOP_REFUSED = "could not stop"
FAILURE_KINDS = {
    NO_TABLE: NO_TABLE,
    f"-- {STOP_REFUSED}:": "a process tree could not be stopped",
    **session_trees.FAILURE_KINDS,
}


@dataclass(frozen=True)
class Settings:
    session_idle_minutes: int = DEFAULT_SESSION_IDLE_MINUTES
    dev_servers: bool = True
    dev_server_pattern: str = reap_machine.DEV_SERVER_PATTERN
    docker_clis: bool = True
    idle_chrome: bool = True


def read_settings(root: Path) -> Settings:
    """`SETTING` off the `projects.toml` of the devkit checkout at `root`; defaults for a
    missing or malformed file, since a scheduled task whose stdout goes nowhere must not
    crash on a hand-edited one."""
    try:
        raw = project_registry.setting(SETTING, repo_root=root)
    except (project_registry.RegistryError, OSError):
        return Settings()
    return settings_of(raw)


def settings_of(raw: object) -> Settings:
    """`SETTING`'s value, as stored, as `Settings`; defaults for anything malformed.
    `devServers`, `dockerClis` and `idleChrome` are bare bools only, so a string cannot
    switch a reap off."""
    if not isinstance(raw, dict):
        return Settings()
    idle = raw.get("sessionIdleMinutes")
    pattern = raw.get("devServerPattern")
    return Settings(
        session_idle_minutes=(
            idle
            if isinstance(idle, int) and not isinstance(idle, bool) and idle > 0
            else DEFAULT_SESSION_IDLE_MINUTES
        ),
        dev_servers=raw.get("devServers") is not False,
        dev_server_pattern=(
            pattern if isinstance(pattern, str) and pattern else reap_machine.DEV_SERVER_PATTERN
        ),
        docker_clis=raw.get("dockerClis") is not False,
        idle_chrome=raw.get("idleChrome") is not False,
    )


@dataclass
class Pass:
    """What one run did, as the artifact and the exit code consume it."""

    lines: list[str] = field(default_factory=list)
    failures: int = 0

    def say(self, line: str) -> None:
        self.lines.append(line)

    def fail(self, line: str) -> None:
        self.lines.append(line)
        self.failures += 1


@dataclass(frozen=True)
class Finding:
    """One candidate, its verdict, and why. `reap` is the verdict; `label` is how the
    artifact names it; `reason` is the evidence in a reader's words."""

    row: reap_machine.Process
    label: str
    reason: str
    reap: bool


@dataclass
class Plan:
    """Everything one pass operates on, resolved once."""

    table: list[reap_machine.Process]
    store: Path
    settings: Settings
    root: Path | None = None  # the directory the checkouts live in, when known
    projects: tuple[str, ...] = ()
    known: frozenset[int] = frozenset()  # server pids `rc-servers.py` owns
    now: float = field(default_factory=time.time)
    unlinked: str = ""  # why Git Bash's parent links could not be read, "" when they were
    # Which session started a process; `build_plan` asks the machine the table came from.
    session_of: reap_machine.SessionOf = reap_machine.no_session
    # Which processes have a window open; `build_plan` asks the machine here too.
    windows: idle_chrome.WindowReader = idle_chrome.no_windows
    pause: Callable[[float], None] = time.sleep

    def table_row(self, pid: int) -> reap_machine.Process:
        for row in self.table:
            if row.pid == pid:
                return row
        raise KeyError(pid)


# --- the three assessments --------------------------------------------------------


def assess_sessions(plan: Plan) -> list[Finding]:
    """Every spawned session, idle ones marked for reaping."""
    findings = []
    for session in reap_machine.sessions(plan.table):
        project = plan.root / session.project if plan.root else None
        label = f"session {session.session_id} (pid {session.row.pid}, {session.project})"
        latest = reap_machine.session_activity(session.session_id, project, plan.store)
        if latest is None:
            findings.append(Finding(session.row, label, "activity unknown", False))
            continue
        minutes = int((plan.now - latest) // 60)
        idle = minutes >= plan.settings.session_idle_minutes
        findings.append(Finding(session.row, label, f"idle {minutes} min", idle))
    return findings


def assess_strays(plan: Plan, session_findings: Sequence[Finding]) -> list[Finding]:
    """Named servers the state file does not own, reapable once nothing live is under them.

    A stray with an active session is kept whole: `taskkill /T` on the server takes the
    session with it, and the session's own verdict is the one that matters. Only a
    project the workspace serves is ever a stray -- a server for some other project was
    started by hand, and by-hand is not this job's.
    """
    verdicts = {finding.row.pid: finding.reap for finding in session_findings}
    findings = []
    for pid, name in sorted(reap_machine.daemons(plan.table).items()):
        if pid in plan.known or name not in plan.projects:
            continue
        children = [row.pid for row in plan.table if row.ppid == pid and row.pid in verdicts]
        active = [child for child in children if not verdicts[child]]
        label = f"stray server {name} (pid {pid}, not in rc-servers state)"
        if active:
            reason = f"{len(active)} active session(s) under it"
        elif children:
            reason = f"{len(children)} idle session(s) under it"
        else:
            reason = "no sessions under it"
        findings.append(Finding(plan.table_row(pid), label, reason, not active))
    return findings


def ownerless(plan: Plan, row: reap_machine.Process, label: str, reason: str) -> Finding:
    """An orphan's finding: reaped, unless Git Bash's links are unknown. Without them a
    live session's own run reads as an orphan (451d7a56), so nothing is ended on that."""
    if plan.unlinked:
        reason = f"{reason}, but Git Bash could not be asked who owns it: {plan.unlinked}"
    return Finding(row, label, reason, not plan.unlinked)


def assess_dev_servers(plan: Plan) -> list[Finding]:
    """Orphaned dev servers, every one of which `ownerless` reaps: the test *is* the verdict."""
    if not plan.settings.dev_servers:
        return []
    findings = []
    for row in reap_machine.dev_servers(
        plan.table, plan.settings.dev_server_pattern, session_of=plan.session_of
    ):
        argv = reap_machine.argv_of(row.cmdline)
        shown = " ".join(re.split(r"[\\/]", token.strip('"'))[-1] for token in argv[:4])
        label = f"dev server pid {row.pid} `{shown}`"
        findings.append(ownerless(plan, row, label, "no living owner above it"))
    return findings


# Why an orphaned docker CLI with no readable command line is kept. The table reads one
# with the least access Windows has (`win_process_table`), so a row without one is a
# process this token may not open, and so may not stop: on 2026-12-19 an administrator's
# SSH login left a `docker` whose `taskkill` answered "Access is denied" and failed the
# job every pass (c503a7ee). Ending it is an elevated step, not this unelevated job's.
OUT_OF_REACH = "runs elevated or as another user, which this job cannot stop"


def assess_docker_clis(plan: Plan) -> list[Finding]:
    """Orphaned docker CLIs past their minimum age, reapable as dev servers are, bar one
    this job could not even read (`OUT_OF_REACH`)."""
    if not plan.settings.docker_clis:
        return []
    findings = []
    for row in reap_machine.docker_clis(plan.table, plan.now):
        argv = reap_machine.argv_of(row.cmdline)
        shown = " ".join([row.name, *(token.strip('"') for token in argv[1:5])])
        minutes = int((plan.now - row.created) // 60)
        label = f"docker cli pid {row.pid} `{shown}`"
        reason = f"no living owner above it, {minutes} min old"
        if not row.cmdline.strip():
            findings.append(Finding(row, label, f"{reason}, but {OUT_OF_REACH}", False))
            continue
        findings.append(ownerless(plan, row, label, reason))
    return findings


def assess_chrome(plan: Plan) -> list[Finding]:
    """The person's own Chrome once it has no window open. One whose windows this pass
    cannot see is reported and kept."""
    if not plan.settings.idle_chrome:
        return []
    findings = []
    rows = idle_chrome.browsers(plan.table, plan.now)
    for row, said in idle_chrome.leftovers(rows, plan.windows, plan.pause):
        minutes = int((plan.now - row.created) // 60)
        reason = f"{said}, started {minutes} min ago"
        findings.append(Finding(row, f"chrome pid {row.pid}", reason, said != idle_chrome.UNSEEN))
    return findings


def assess(plan: Plan) -> list[Finding]:
    """Every finding, sessions first so a stray's verdict can read theirs.

    A session under a stray that is itself being reaped is reported but not acted on
    twice: `act` skips a row whose ancestor is also on the list.
    """
    session_findings = assess_sessions(plan)
    return [
        *session_findings,
        *assess_strays(plan, session_findings),
        *assess_dev_servers(plan),
        *assess_docker_clis(plan),
        *assess_chrome(plan),
    ]


# --- acting ----------------------------------------------------------------------


Stopper = Callable[[int], str]


def act(
    plan: Plan,
    findings: Sequence[Finding],
    report: Pass,
    stop: Stopper,
    history: Path | None,
    when: _dt.datetime,
) -> int:
    """Stop every finding marked for reaping. The count stopped.

    A row under another row on the list is left to that one's `/T`; reporting it as
    "with <parent>" rather than stopping it separately is what keeps the history honest
    about how many processes the pass actually ended.
    """
    reaping = {finding.row.pid for finding in findings if finding.reap}
    stopped = 0
    for finding in findings:
        if not finding.reap:
            report.say(f"{finding.label}: {finding.reason} -- kept")
            continue
        covered = [
            row for row in reap_machine.ancestors(plan.table, finding.row.pid) if row.pid in reaping
        ]
        if covered:
            report.say(f"{finding.label}: {finding.reason} -- with pid {covered[0].pid}")
            continue
        error = stop(finding.row.pid)
        if error:
            report.fail(f"{finding.label}: {finding.reason} -- {STOP_REFUSED}: {error}")
            continue
        stopped += 1
        report.say(f"{finding.label}: {finding.reason} -- reaped")
        if history is not None:
            append_history(
                history, f"{when.isoformat(timespec='seconds')} {finding.label}: {finding.reason}"
            )
    return stopped


def append_history(path: Path, line: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        # The reap already happened; a history line that could not be written is not a
        # reason to report the reap as failed, and the artifact still carries it.
        return


def describe(findings: Sequence[Finding], report: Pass) -> None:
    """`status`: every finding with the verdict it *would* get."""
    for finding in findings:
        verdict = "would reap" if finding.reap else "kept"
        report.say(f"{finding.label}: {finding.reason} -- {verdict}")


# --- the artifact ------------------------------------------------------------------


def cause_line(lines: Sequence[str], failures: int) -> str:
    """A failed pass's last line: `error: ` and each kind of failure its `lines` name,
    once each, in `FAILURE_KINDS` order. `""` for a pass that did not fail.

    `log-wrap.py` files a scheduled job's `cause=` from an `error:` line, and from the
    last line printed when there is none. Here that was a failure naming its tree and
    the file the filesystem refused, and the fold keeps a basename: one reap defect on
    two trees, `arrow.dll` and `_greenlet.pyd`, filed two ledger groups and sent a fixer
    at a defect whose fix was in review (9d0f1476). The kinds name neither, and the
    artifact above them keeps both.
    """
    if not failures:
        return ""
    found = {
        next((kind for marker, kind in FAILURE_KINDS.items() if marker in line), "")
        for line in lines
    }
    kinds = [kind for kind in dict.fromkeys(FAILURE_KINDS.values()) if kind in found]
    return "error: " + ("; ".join(kinds) or "reap-stale failed")


def render(lines: Sequence[str], failures: int, when: _dt.datetime, mode: str) -> str:
    head = f"# reap-stale {when.isoformat(timespec='seconds')} [{mode}] -- {failures} failure(s)"
    cause = cause_line(lines, failures)
    return "\n".join([head, *lines, *([cause] if cause else []), ""])


def write_artifact(text: str, root: Path = REPO_ROOT) -> None:
    path = root / ARTIFACT
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def build_plan(
    table: list[reap_machine.Process],
    checkouts: Path,
    root: Path,
    report: Pass,
    store: Path | None = None,
) -> Plan:
    """Resolve the settings of the devkit checkout at `root` and its state file into a
    `Plan` for the checkouts under the projects root `checkouts`.

    No served projects -- the setting unset, or `projects.toml` missing or malformed --
    is said, and the pass goes on with what needs none: dev servers, and sessions whose
    store directory carries their id. Strays need the served-project list, so none are
    found without one -- reported, not assumed.
    """
    plan = Plan(
        table=table,
        store=rc_machine.sessions_store() if store is None else store,
        settings=read_settings(root),
        known=frozenset(rc_machine.State.load(root / RC_STATE).servers.values()),
        root=checkouts,
        projects=rc_config.read_config(root).projects,
        session_of=reap_machine.session_pid,
        windows=idle_chrome.read_windows,
    )
    if not plan.projects:
        report.say(f"no `{rc_config.RC_SETTING}` projects -- no served projects, no stray servers")
    return plan


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "mode",
        nargs="?",
        default="status",
        choices=("status", "reap", "maintain"),
        help=(
            "status: report what would be reaped (default). reap: stop it. maintain: what "
            "the scheduler runs -- the same as reap, named so a changed default cannot "
            "silently make the job a no-op."
        ),
    )
    parser.add_argument("--root", type=Path, default=None, help="the projects root")
    parser.add_argument(
        "--devkit",
        type=Path,
        default=REPO_ROOT,
        help="the devkit checkout to write the artifact under (default: this one)",
    )
    return parser.parse_args(sys.argv[1:] if argv is None else argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    root = args.devkit.expanduser().resolve()
    checkouts = sweep.projects_root.from_flags(args.root, root)
    now = _dt.datetime.now()
    report = Pass()

    def finish(code: int) -> int:
        text = render(report.lines, report.failures, now, args.mode)
        write_artifact(text, root)
        print(text, end="")
        return code

    table, why = reap_machine.read_table()
    if table is None:
        report.fail(f"{NO_TABLE} ({why}) -- nothing assessed")
        return finish(2)

    table, unlinked = reap_machine.linked(table)
    plan = build_plan(table, checkouts, root, report)
    plan.unlinked = unlinked
    findings = assess(plan)
    if not findings:
        report.say("nothing left behind")
    apply = args.mode != "status"
    if not apply:
        describe(findings, report)
    else:
        stopped = act(plan, findings, report, reap_machine.stop_tree, root / HISTORY, now)
        report.say(f"stopped {stopped} process tree(s)")
    report.failures += session_trees.sweep_root(checkouts, apply, report.say)
    # Filed on the ledger once each, not counted: an administrator clears it, and a
    # failure every run would send a fixer at it every run.
    elevated_writes.check(checkouts, root, apply, report.say)
    return finish(2 if report.failures else 0)


if __name__ == "__main__":
    sys.exit(main())
