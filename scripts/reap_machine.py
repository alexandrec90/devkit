#!/usr/bin/env python3
"""The machine half of `reap-stale.py`: the process table, and what in it is a leftover.

`reap-stale.py` is the pass the scheduler names and the one that decides; this is
everything that reads the machine or reads one row of it, as pure functions over a table
of `Process` rows so every decision can be exercised against a hand-written table.

What an agent session leaves behind when it ends is not one thing, and each kind has a
different owner of record:

- **A spawned Remote Control session** -- `claude --print --sdk-url ... --session-id
  <id>`, started by an `rc-servers.py` server when a phone opened a conversation. The
  server holds it for as long as the server lives, by `remote-control`'s design, so a
  conversation left open at breakfast is still a 300 MB process at dinner. Its transcript
  is the record of use: `session_activity` reads the newest mtime for that session.
- **A stray Remote Control server** -- `claude remote-control --name <project>` for a
  project the workspace serves, that `rc-servers.py`'s state file does not know about.
  That job tracks servers only by the pids it wrote down, so a server it started under an
  earlier configuration outlives the config change and keeps accepting sessions beside
  the one that replaced it. Six servers with a capacity of eight is how a 16 GB desk came
  to hold forty-eight potential sessions.
- **An orphaned dev server** -- `vite`, `vitest`, `npm run dev` started in the
  background by an agent's shell tool, whose session has since ended. The shell survives
  the session on Windows, so the server's ancestry ends in a process that exists and a
  parent that does not. `is_hosted` asks the only question that separates that from a
  server a person started: does the chain reach something a person is sitting in front
  of? A shell script in between breaks the chain, so `held_by_session` also asks the
  server's environment which session started it.
- **An orphaned test run** -- `python -m pytest`, the same shape by a different road: a
  shell tool call cut off mid-run takes its shell down and leaves the interpreter under
  it running. Harmless in memory, not in effect: two such held pytest's shared temp root
  and failed every other run's teardown with `WinError 5`. It is matched as a dev server
  is, image first, so one classification and one setting cover both.
- **An orphaned docker CLI** -- `docker` or `docker-compose`, the same shape again. On
  2026-10-08 a `docker compose up -d --wait db` whose parent had died spun 650
  CPU-seconds against a wedged engine and never exited. Matched by image alone, since
  every docker CLI is a candidate, and kept until `DOCKER_CLI_MIN_AGE_SECONDS` old: one
  whose owner is alive -- a harness's `compose down`, Docker Desktop's own `docker
  stats` -- is never in scope, however many pile up behind a wedged engine.

**Unknown is busy**, as in `rc_machine`: a table that cannot be read is `None` and the
pass reaps nothing; a transcript store that cannot be read makes every session active;
an ancestry that reaches a living host is owned however old it is. A process Git Bash
started is judged by Git Bash's own parent links (`linked`), and kept while those cannot
be read.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import re
import shlex
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_clis
import msys_links
import rc_machine
import win_process_table

WINDOWS = os.name == "nt"

# `tasklist` would be quicker than PowerShell but reports neither parent pids nor command
# lines, and both are the whole question here.
QUICK_TIMEOUT = 60

# The PowerShell lister's own bound, now only the fallback behind `win_process_table`: on
# 2026-10-07 the WMI query ran past 60 s four passes in a row on a loaded 16 GB desk
# (ba883e41), and past this 240 s twice more (6114e177), which is why it is no longer
# what a Windows pass asks first. Four minutes still leaves the pass most of the reap
# task's ten-minute limit (`install-reap-schedule.task_document`).
TABLE_TIMEOUT = 240

# Process names that mean "a person is on the other end of this": a chain that reaches
# one of them alive is owned, whatever it is doing and however old it is. Shells are
# deliberately absent -- `bash`, `pwsh`, `cmd` -- because a shell whose owner has gone is
# exactly the shape an orphan takes. `svchost` and `services` cover the scheduler's own
# children on Windows, so a preview server a scheduled task started is not a stray.
HOSTS = frozenset(
    {
        "claude",
        "codex",
        "code",
        "cursor",
        "windowsterminal",
        "explorer",
        "svchost",
        "services",
        "tmux",
        "sshd",
        "systemd",
        "launchd",
        "init",
    }
)

# Only these images are ever a dev-server candidate. The pattern below is matched
# against a command line, and a command line is also where an editor names the file it
# has open -- `Code.exe ... vite.config.ts` would match `vite` -- so the image is checked
# first and the pattern second. The Python images are here for pytest alone, and the
# pattern names it only as `-m pytest` or as the `pytest` launcher itself: a Python
# command line is where a script's arguments go, and `--note "pytest ..."` is not a run.
TEST_RUN_NAMES = frozenset({"python", "python3", "pythonw", "py", "pytest"})
DEV_SERVER_NAMES = TEST_RUN_NAMES | {"node", "npm", "npx", "bun", "deno"}

# What Claude Code sets in every shell it starts, to its own pid; children inherit it.
SESSION_VARIABLE = "CLAUDE_PID"

DEV_SERVER_PATTERN = (
    r"\bvite\b|\bvitest\b|\bwebpack\b|\bnext(\.js)?\"?\s+dev\b"
    r"|\bnpm(-cli\.js|\.exe|\.cmd)?\"?\s+run\s+dev\b"
    r"|(^|\s)-m\s+pytest\b|(^\"?|[\\/])pytest(\.exe)?\"?(\s|$)"
)

# The docker CLI images. `docker compose` runs the `docker-compose` plugin as a child of
# `docker`, so only the top of such a pair is ever returned.
DOCKER_CLI_NAMES = frozenset({"docker", "docker-compose"})

# Docker Desktop's own processes own the CLIs they run (`docker stats` for the dashboard).
# They are hosts for a docker CLI and for nothing else: Docker Desktop started by a
# scheduled restart has a dead parent itself, so `HOSTS` alone would read its children
# as orphans.
DOCKER_HOSTS = HOSTS | {
    "docker desktop",
    "com.docker.backend",
    "com.docker.build",
    "com.docker.service",
}

# How old an unowned docker CLI must be before it is reaped. Its owner is gone, so
# nobody is reading what it prints, but a `compose up --wait` or a `build` legitimately
# runs for minutes, and a pid whose parent exited a moment ago is the one row a table
# snapshot can get wrong. Twice the reap interval: an orphan lives at most three passes.
DOCKER_CLI_MIN_AGE_SECONDS = 30 * 60

# Seconds between the polite `taskkill` and the `/F`. Shorter than `rc_machine`'s: a
# leftover has, by definition, nobody waiting on what it writes on the way out.
STOP_GRACE_SECONDS = 5

# `taskkill /T /F` exits non-zero when any pid in the tree could not be ended, and that
# includes a child that exited on its own first ("There is no running instance") or was
# already tearing down ("The operation attempted is not supported"). Its exit code is
# therefore not the verdict: what is still running a moment later is. Every pid its
# errors name is probed, the root included, so a real survivor is still reported.
FORCE_SETTLE_SECONDS = 2
# Not the "(child process of PID <parent>)" each error also names: that parent is the
# root's own when the root is the pid refused, alive and never asked to stop (c503a7ee).
_TASKKILL_PID = re.compile(r"(?<!child process of )\bPID (\d+)")

PS_QUERY = (
    "Get-CimInstance Win32_Process | "
    "Select-Object ProcessId,ParentProcessId,Name,CommandLine,"
    "PrivatePageCount,WorkingSetSize,CreationDate | ConvertTo-Json -Compress"
)

# `ConvertTo-Json` renders a CIM date one of two ways depending on which PowerShell
# answered: Windows PowerShell writes `\/Date(<ms since epoch>)\/`, pwsh writes ISO 8601.
_CIM_DATE = re.compile(r"Date\((-?\d+)\)")

Runner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]


@dataclass(frozen=True)
class Process:
    """One row of the table. `name` is the bare lowercase stem, `claude` not `claude.EXE`.

    Memory and age are `memory-inventory.py`'s concern: absent from a POSIX `ps` row and
    from any hand-written table that does not care, and ignored by every classification
    here, so a table built without them classifies exactly as one built with them.
    """

    pid: int
    ppid: int
    name: str
    cmdline: str
    private: int = 0  # bytes this process alone has committed
    rss: int = 0  # working set, bytes
    created: float = 0.0  # epoch seconds; 0.0 when unknown


@dataclass(frozen=True)
class Session:
    """A spawned Remote Control session: its row, its id, and the server's project."""

    row: Process
    session_id: str
    project: str


def run_command(
    argv: Sequence[str], timeout: float = QUICK_TIMEOUT
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(argv),
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
        creationflags=rc_machine.NO_WINDOW,
    )


def run_table_command(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    """`run_command` under `TABLE_TIMEOUT`, the table lister's own bound."""
    return run_command(argv, timeout=TABLE_TIMEOUT)


# --- the table -----------------------------------------------------------------


def table_argv(windows: bool = WINDOWS) -> list[str]:
    """The lister that reports parent pids and command lines on this platform."""
    if windows:
        return ["powershell", "-NoProfile", "-NonInteractive", "-Command", PS_QUERY]
    return ["ps", "-eo", "pid=,ppid=,comm=,args="]


def parse_windows_table(text: str) -> list[Process]:
    """`ConvertTo-Json` output: a list of objects, or one bare object for one row.

    `CommandLine` is `null` for the system processes and for any the caller may not
    inspect, and those rows are kept with an empty command line: they are still parents,
    and an ancestry that dropped them would end early and read as orphaned.
    """
    try:
        payload = json.loads(text or "")
    except json.JSONDecodeError:
        return []
    rows = payload if isinstance(payload, list) else [payload]
    table = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        pid, ppid = row.get("ProcessId"), row.get("ParentProcessId")
        if isinstance(pid, bool) or not isinstance(pid, int) or not isinstance(ppid, int):
            continue
        name, cmdline = row.get("Name"), row.get("CommandLine")
        private, rss = row.get("PrivatePageCount"), row.get("WorkingSetSize")
        table.append(
            Process(
                pid,
                ppid,
                agent_clis.normalise_process(name if isinstance(name, str) else ""),
                cmdline if isinstance(cmdline, str) else "",
                private=max(0, private) if isinstance(private, int) else 0,
                rss=max(0, rss) if isinstance(rss, int) else 0,
                created=cim_epoch(row.get("CreationDate")),
            )
        )
    return table


def cim_epoch(value: object) -> float:
    """A CIM date as `ConvertTo-Json` wrote it, in epoch seconds; `0.0` for anything else."""
    if not isinstance(value, str):
        return 0.0
    match = _CIM_DATE.search(value)
    if match:
        return int(match.group(1)) / 1000.0
    try:
        return _dt.datetime.fromisoformat(value).timestamp()
    except ValueError:
        return 0.0


def parse_posix_table(text: str) -> list[Process]:
    """`ps -eo pid=,ppid=,comm=,args=`: four whitespace columns, the last one free text."""
    table = []
    for line in text.splitlines():
        parts = line.split(None, 3)
        if len(parts) < 3 or not (parts[0].isdigit() and parts[1].isdigit()):
            continue
        args = parts[3] if len(parts) == 4 else ""
        table.append(
            Process(int(parts[0]), int(parts[1]), agent_clis.normalise_process(parts[2]), args)
        )
    return table


NativeReader = Callable[[], tuple[list[win_process_table.Row] | None, str]]


def native_table(read: NativeReader = win_process_table.read) -> tuple[list[Process] | None, str]:
    """The Windows table read in-process (`win_process_table`), as `Process` rows."""
    rows, why = read()
    if not rows:
        return None, why or "the native table held no process"
    return [
        Process(
            row.pid,
            row.ppid,
            agent_clis.normalise_process(row.image),
            row.cmdline,
            private=row.private,
            rss=row.rss,
            created=row.created,
        )
        for row in rows
    ], ""


def read_table(
    run: Runner = run_table_command,
    windows: bool = WINDOWS,
    native: NativeReader = win_process_table.read,
) -> tuple[list[Process] | None, str]:
    """`(every process on the machine, "")`, or `(None, why the machine could not be asked)`.

    On Windows the table is read in-process first, and the PowerShell lister is asked
    only when that fails -- it is the read that stalled past every bound it was given
    (`TABLE_TIMEOUT`). An empty table is reported as `None` too: this process is in any
    table that was actually read, so empty means the lister answered with something the
    parser could not use, and a pass that trusted it would find nothing owned and reap
    everything. The reason names the kind -- a timeout, an exit code, an answer nothing
    parsed -- because the four failures that set `TABLE_TIMEOUT` said only "could not be
    read", and the timeout had to be inferred from how long each run took.
    """
    if not windows:
        return _listed_table(run, windows)
    table, native_why = native_table(native)
    if table is not None:
        return table, ""
    table, why = _listed_table(run, windows)
    return table, (f"{native_why}, and {why}" if why else "")


def _listed_table(run: Runner, windows: bool) -> tuple[list[Process] | None, str]:
    """The table as the platform's lister reports it: PowerShell's WMI query, or `ps`."""
    try:
        result = run(table_argv(windows))
    except subprocess.TimeoutExpired as error:
        return None, f"the lister did not answer within {error.timeout:g} s"
    except (OSError, subprocess.SubprocessError) as error:
        return None, f"the lister could not run: {error}"
    if result.returncode != 0:
        said = (result.stderr or "").strip().splitlines()
        return None, f"the lister exited {result.returncode}" + (f": {said[-1]}" if said else "")
    table = parse_windows_table(result.stdout) if windows else parse_posix_table(result.stdout)
    if not table:
        return None, "the lister's answer held no process"
    return table, ""


def process_table(
    run: Runner = run_table_command,
    windows: bool = WINDOWS,
    native: NativeReader = win_process_table.read,
) -> list[Process] | None:
    """Every process on the machine, or `None` when the machine could not be asked."""
    return read_table(run, windows, native)[0]


def argv_of(cmdline: str) -> list[str]:
    """A command line as tokens, quotes kept.

    `posix=False` so a Windows path's backslashes survive; the tokens compared here --
    `remote-control`, `--name`, `--session-id` -- are never quoted, so keeping the quotes
    on the ones that are costs nothing.
    """
    try:
        return shlex.split(cmdline, posix=False)
    except ValueError:
        return []


# --- ancestry ------------------------------------------------------------------


def ancestors(table: Sequence[Process], pid: int) -> list[Process]:
    """The chain above `pid`, nearest first, ending where a parent is not in the table.

    A parent pid that names nothing is the ordinary end of an orphan's chain: Windows
    keeps the dead parent's pid on the child forever. The seen-set bounds it -- pid 0 is
    its own parent, and a recycled pid can close a loop.
    """
    rows = {row.pid: row for row in table}
    chain: list[Process] = []
    seen = {pid}
    current = rows.get(pid)
    while current is not None and current.ppid not in seen:
        parent = rows.get(current.ppid)
        if parent is None:
            break
        chain.append(parent)
        seen.add(parent.pid)
        current = parent
    return chain


LinkReader = Callable[[], "tuple[msys_links.Links | None, str]"]


def linked(
    table: Sequence[Process], read: LinkReader = msys_links.read
) -> tuple[list[Process], str]:
    """`table` with each Git Bash process under its real parent, and why not if it is not.

    A row Git Bash `exec`ed names a Windows parent that is already dead (`msys_links`),
    so the ancestry here would read a live session's `timeout ... pytest` as ownerless.
    The parent becomes the nearest MSYS ancestor the table holds; a row with none keeps
    its own. A reason means the links are unknown, and so is every verdict of "no owner".
    """
    links, why = read()
    if links is None:
        return list(table), why or "its process list could not be read"
    pids = {row.pid for row in table}
    rows = []
    for row in table:
        parent = next((pid for pid in links.get(row.pid, ()) if pid in pids), row.ppid)
        rows.append(replace(row, ppid=parent))
    return rows, ""


def is_hosted(table: Sequence[Process], pid: int, hosts: frozenset[str] = HOSTS) -> bool:
    """Whether something a person sits in front of is still above `pid`."""
    return any(row.name in hosts for row in ancestors(table, pid))


# --- Remote Control rows -------------------------------------------------------


def rc_daemon_name(row: Process) -> str:
    """The `--name` of a `claude remote-control` server, or "" for anything else.

    The mode must be the first argument, not merely present: a session whose prompt
    mentions `remote-control` carries the word on its command line too. A server started
    without `--name` is not devkit's -- `rc_machine.launch_argv` always passes one -- and
    is left alone under whatever name it generated for itself.
    """
    if row.name != "claude":
        return ""
    argv = argv_of(row.cmdline)
    if argv[1:2] != ["remote-control"]:
        return ""
    try:
        return argv[argv.index("--name") + 1]
    except (ValueError, IndexError):
        return ""


def spawned_session_id(row: Process) -> str:
    """The `--session-id` of a session a server spawned, or "" for any other `claude`.

    `--sdk-url` is the marker: an interactive session has no such flag, and the one
    thing this must never return an id for is a session with a person typing into it.
    """
    if row.name != "claude":
        return ""
    argv = argv_of(row.cmdline)
    if "--sdk-url" not in argv:
        return ""
    try:
        return argv[argv.index("--session-id") + 1]
    except (ValueError, IndexError):
        return ""


def daemons(table: Sequence[Process]) -> dict[int, str]:
    """`pid -> project` for every named Remote Control server in the table."""
    return {row.pid: name for row in table if (name := rc_daemon_name(row))}


def sessions(table: Sequence[Process]) -> list[Session]:
    """Every spawned session whose parent is a named server, oldest pid first.

    Only children of a server: a `--sdk-url` process with some other parent was started
    by something this job knows nothing about, and "knows nothing about" is not a reason
    to kill it.
    """
    servers = daemons(table)
    found = [
        Session(row, session_id, servers[row.ppid])
        for row in table
        if row.ppid in servers and (session_id := spawned_session_id(row))
    ]
    return sorted(found, key=lambda session: session.row.pid)


def newest_transcript(directory: Path) -> float:
    """Newest `*.jsonl` mtime under one store directory, `0.0` for none."""
    mtimes = []
    for path in directory.glob("*.jsonl"):
        try:
            mtimes.append(path.stat().st_mtime)
        except OSError:
            continue
    return max(mtimes) if mtimes else 0.0


def session_activity(session_id: str, project: Path | None, store: Path) -> float | None:
    """When one spawned session last wrote its transcript; `None` when that is unknowable.

    A session spawned into a worktree runs in `.claude/worktrees/bridge-<id>` -- the tier
    a remote Claude session spawns into, which is Claude's own rather than Codex's -- and the
    store files that directory under a name carrying the id, so the id finds it. One
    spawned in place shares the project's own directory with every other session there,
    and the newest transcript in it may be an interactive session's -- which errs
    towards "active", the right direction. No project directory and no id match is
    `None`, and `None` is kept.
    """
    if not store.is_dir():
        return None
    key = rc_machine.slug(session_id)
    try:
        matched = [path for path in store.iterdir() if key and key in path.name and path.is_dir()]
    except OSError:
        return None
    if matched:
        return max(newest_transcript(path) for path in matched)
    if project is None:
        return None
    return rc_machine.last_activity(project, store)


# --- dev servers ---------------------------------------------------------------


SessionOf = Callable[[int], "int | None"]


def no_session(_pid: int) -> int:
    """The `session_of` of a table with no machine behind it: ancestry alone decides."""
    return 0


def session_pid(
    pid: int,
    environment: Callable[[int], dict[str, str] | None] = win_process_table.process_environment,
    windows: bool = WINDOWS,
) -> int | None:
    """The pid of the Claude session whose tool call started `pid`, off its environment.

    0 when it names none, None when its environment cannot be read. Off Windows always 0:
    the parent link this stands in for survives an `exec` there.
    """
    if not windows:
        return 0
    found = environment(pid)
    if found is None:
        return None
    value = found.get(SESSION_VARIABLE, "")
    return int(value) if value.isdecimal() else 0


def held_by_session(table: Sequence[Process], row: Process, session_of: SessionOf) -> bool:
    """Whether the session that started the dev server `row` is still running.

    Ancestry misses it when a shell script is in between. MSYS runs a script's
    interpreter by replacing the process, and Windows has no `exec`, so the child's
    parent pid names a process that is gone; npm's own launcher is such a script
    (27b8443c). `linked` mends that only while MSYS still lists the shells in between.
    A pytest is never held: one cut off with its shell is the leftover this
    looks for while its session lives on. A session younger than `row` is a recycled pid.
    """
    if row.name in TEST_RUN_NAMES:
        return False
    named = session_of(row.pid)
    if named is None:
        return True
    return any(
        owner.pid == named
        and owner.name == "claude"
        and not (owner.created and row.created and owner.created > row.created)
        for owner in table
    )


def dev_servers(
    table: Sequence[Process],
    pattern: str = DEV_SERVER_PATTERN,
    hosts: frozenset[str] = HOSTS,
    session_of: SessionOf = no_session,
) -> list[Process]:
    """Dev servers with no living owner -- the top of each orphaned tree only.

    `taskkill /T` takes a tree from the pid it is given, so of `npm run dev` and the
    `vite` it spawned only the `npm` is returned; naming both would kill the second one
    twice and report a failure for the one that was already gone. A caller that acts on
    the answer passes `session_pid` as `session_of` (`held_by_session`).
    """
    regex = re.compile(pattern, re.IGNORECASE)
    matched = {
        row.pid: row for row in table if row.name in DEV_SERVER_NAMES and regex.search(row.cmdline)
    }
    orphans = []
    for row in matched.values():
        if is_hosted(table, row.pid, hosts):
            continue
        if any(parent.pid in matched for parent in ancestors(table, row.pid)):
            continue
        if held_by_session(table, row, session_of):
            continue
        orphans.append(row)
    return sorted(orphans, key=lambda row: row.pid)


def docker_clis(
    table: Sequence[Process],
    now: float,
    min_age: float = DOCKER_CLI_MIN_AGE_SECONDS,
    hosts: frozenset[str] = DOCKER_HOSTS,
) -> list[Process]:
    """Docker CLIs with no living owner, at least `min_age` seconds old -- tops only.

    An unknown start time (`created` 0.0, as on every POSIX row) is too young to reap:
    unknown is busy. The age is the top's own, so a young `docker` over an old
    `docker-compose` is still young.
    """
    matched = {row.pid: row for row in table if row.name in DOCKER_CLI_NAMES}
    orphans = []
    for row in matched.values():
        if is_hosted(table, row.pid, hosts):
            continue
        if any(parent.pid in matched for parent in ancestors(table, row.pid)):
            continue
        if row.created <= 0 or now - row.created < min_age:
            continue
        orphans.append(row)
    return sorted(orphans, key=lambda row: row.pid)


# --- stopping ------------------------------------------------------------------


def pid_alive(pid: int, run: Runner = run_command, windows: bool = WINDOWS) -> bool:
    """Whether anything is running as `pid`. Unknown is alive, so a failed probe escalates
    to the `/F` a dead process cannot mind."""
    if not windows:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            return True
        return True
    try:
        result = run(rc_machine.pid_query_argv(pid))
    except (OSError, subprocess.SubprocessError):
        return True
    if result.returncode != 0:
        return True
    return bool(rc_machine.parse_pid_image(result.stdout or ""))


def stop_tree(
    pid: int,
    run: Runner = run_command,
    sleep: Callable[[float], None] = time.sleep,
    windows: bool = WINDOWS,
) -> str:
    """Stop `pid` and everything under it. "" on success, else the reason.

    `rc_machine.stop_argv`'s `/T`, for its reason: a session spawns MCP servers and a
    dev server spawns workers, and leaving those behind leaks the memory the reap was
    for. Polite first, `/F` only for what is still there after the grace, and a failed
    `/F` is judged by what survives it (`FORCE_SETTLE_SECONDS`), not by its exit code.
    Off Windows this reports rather than pretends: the pass is read-only there.
    """
    if not windows:
        return "stopping processes is only implemented on Windows"
    try:
        run(rc_machine.stop_argv(pid))
        sleep(STOP_GRACE_SECONDS)
        if not pid_alive(pid, run, windows):
            return ""
        result = run(rc_machine.stop_argv(pid, force=True))
        if result.returncode == 0:
            return ""
        complaint = (result.stderr or result.stdout or "taskkill failed").strip()
        sleep(FORCE_SETTLE_SECONDS)
        named = dict.fromkeys([pid, *(int(found) for found in _TASKKILL_PID.findall(complaint))])
        survivors = [each for each in named if pid_alive(each, run, windows)]
    except (OSError, subprocess.SubprocessError) as error:
        return str(error)
    if not survivors:
        return ""
    return f"still running: pid {', '.join(map(str, survivors))} -- {complaint}"
