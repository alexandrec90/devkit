#!/usr/bin/env python3
"""See every PC in one place, and move a collector from whichever one you are sitting at.

`collectors.py` keeps a collector running on the machine assigned it, and `move` hands one
to another machine, but it sees one machine and has to be typed on the one that runs it.
This is the layer above that: it asks every PC on the tailnet what it has free and what it
runs, with no list of machines to maintain. Adding a PC means joining the tailnet and
running OpenSSH Server: each PC publishes its login, key and address and configures itself
from the others' (`fleet_ssh.py`, which `devkit-after-merge` runs every cycle). An
administrator login's keys are added by the elevated worker (`fleet-authorize`), so
nothing is left to a person but installing that worker, once per PC.

    fleet.py                            # every PC: memory, collectors, what is wrong
    fleet.py move PROJECT --to HOST     # from any PC, whichever one runs it
    fleet.py rebalance                  # which move would relieve the shortest PC
    fleet.py rebalance --apply          # make that one move
    fleet.py probe                      # this PC as JSON: what the others read over SSH
    fleet.py join                       # publish this PC for SSH, configure the others,
                                        # and name the PC that keeps Claude sessions
    fleet.py pull HOST                  # fast-forward HOST's devkit checkout now

A PC that does not answer says why in words (`fleet_ssh.diagnose`): no published login,
no config entry here, its key not authorized there, sshd not listening, or offline.

**Nothing here moves data or keeps state.** A move is `collectors.py move` run on the
machine that owns the collector, over SSH when that is not this one, and the destination
picks it up on its own next pass as it always has. So a PC that cannot be reached costs a
row saying so, and the collectors keep running exactly as they were.

**One move at a time, and only what opted in.** A collector may be picked by `rebalance`
only if it declares `"rebalance": true`, because some moves are not free: ibkr_trader's
carries a 35 GB database and is down for the dump, and social-scraper's browser logins
belong to one machine. A named `move` is not limited this way: it needs only a `handoff`.

**A rebalance has to help.** It moves nothing unless the destination stays above
`FLOOR_GB + MARGIN_GB` afterwards, so a move cannot simply transfer the shortage, and it
says when the memory is not held by anything it may move. The largest user of memory on a
workstation is usually not a collector.

A collector's footprint is the larger of what its containers use now and the `memoryGb` it
declares. The declaration covers what `docker stats` cannot see: a scheduled collector's
Chrome exists only during a run.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collector_handoff as handoff
import collectors_config as config
import devkit_schtasks
import fleet_ssh
import git_trust
import host_memory
import session_sync
import sweep

REPO_ROOT = Path(__file__).resolve().parents[1]

# Below this a machine is short of memory. Two gigabytes is about where the pool's gateway
# started missing its keepalives on a 16 GB PC.
FLOOR_GB = 2.0
# What a destination keeps above the floor after a move, so one busy agent session there
# does not make it the next machine a rebalance moves away from.
MARGIN_GB = 2.0

# Peers that can run a collector, as Tailscale spells their OS: a phone on the tailnet is
# a peer too, and is not a machine to report as unreachable.
WORKSTATIONS = frozenset({"windows", "linux", "macOS"})

SSH = (
    "ssh",
    "-o",
    "BatchMode=yes",
    "-o",
    "ConnectTimeout=8",
    # The long pause of a dump says nothing on the wire, so keepalives tell it from a hang.
    "-o",
    "ServerAliveInterval=30",
    # OpenSSH's post-quantum notice is a warning on stderr: not a failure to report.
    "-o",
    "LogLevel=ERROR",
)
TAILSCALE_TIMEOUT = 15
PROBE_TIMEOUT = 60
DOCKER_TIMEOUT = 30
SCHTASKS_TIMEOUT = 30

# The job that keeps a machine's collectors running (`install-collectors.py`'s
# `TASK_NAME`). An assignment of `run` on a machine where it is disabled or missing is
# a collector nothing runs, and that machine's own `collectors.py status` cannot say so:
# it reads the assignment, not whether anything will act on it.
KEEPER = "devkit-collectors"
WINDOWS = sys.platform == "win32"

# Said for a machine that answered SSH but whose devkit checkout predates this script:
# reachable, with the remedy, rather than the bare interpreter error it printed.
OUTDATED = "answers, but its devkit checkout has no scripts/fleet.py -- pull devkit there"
# Said for a workstation Tailscale lists but not as online.
OFFLINE = "offline on Tailscale: the PC is off, asleep or signed out of the tailnet"

Runner = Callable[[Sequence[str], int], tuple[int, str]]
Mover = Callable[[Sequence[str]], int]


def spawn(argv: Sequence[str], timeout: int) -> tuple[int, str]:
    """Exit code and stdout. Stderr joins it only on failure, where it is the reason.

    Window-less, because a scheduled job reaches it: `fleet-audit.py` gathers every PC
    through it under the scheduler (`windowless-jobs.md`), where each `tailscale` and
    `ssh` would otherwise flash a console. It captures, so the flag costs no output."""
    try:
        done = subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            creationflags=sweep.NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 124, f"{type(exc).__name__}: {exc}"
    return done.returncode, done.stdout if done.returncode == 0 else done.stderr or done.stdout


def inherited_streams() -> dict[str, Any]:
    """This process's stdout and stderr, named, so a window-less child still writes to
    them rather than to the console the flag gives it (`docker-maint.inherited_streams`,
    `windowless-jobs.md`). One with no real descriptor -- None under `pythonw.exe`, a
    capture object under pytest -- is left to inherit."""
    streams: dict[str, Any] = {}
    for key, stream in (("stdout", sys.stdout), ("stderr", sys.stderr)):
        try:
            stream.fileno()
        except (AttributeError, OSError, ValueError):
            continue
        streams[key] = stream
    return streams


def inherit(argv: Sequence[str]) -> int:
    """Run a move with its output on this terminal: it can take an hour, and says why."""
    return subprocess.run(
        list(argv), check=False, creationflags=sweep.NO_WINDOW, **inherited_streams()
    ).returncode


@dataclass(frozen=True)
class Machine:
    """One PC as it answered, or as far as it could be asked (`error`)."""

    host: str
    available_gb: float = 0.0
    assignment: Mapping[str, str] = field(default_factory=dict)
    measured_gb: Mapping[str, float] = field(default_factory=dict)
    ready: frozenset[str] = frozenset()
    error: str = ""
    # Whether `KEEPER` is registered and enabled there; None when it was not asked (off
    # Windows, or a probe from a checkout older than the question).
    kept: bool | None = None

    @property
    def runs(self) -> list[str]:
        return sorted(p for p, mode in self.assignment.items() if mode == config.RUN)


@dataclass(frozen=True)
class Move:
    """One move a rebalance chose, and how much it takes off the source."""

    project: str
    source: str
    dest: str
    frees_gb: float


def tailnet_hosts(status_json: str) -> tuple[list[str], list[str]]:
    """The workstations `tailscale status --json` shows online, and those it shows offline,
    spelled as `collector_handoff.host_key` spells a machine."""
    status = json.loads(status_json)
    peers = [status.get("Self") or {}, *(status.get("Peer") or {}).values()]
    online: list[str] = []
    offline: list[str] = []
    for peer in peers:
        name = handoff.host_key(peer.get("HostName") or "")
        if name and peer.get("OS") in WORKSTATIONS:
            (online if peer.get("Online") else offline).append(name)
    return sorted(online), sorted(offline)


def container_gb(stats: str, projects: Sequence[str]) -> dict[str, float]:
    """Gigabytes per declared project from `docker stats` lines of `<name> <used>`.

    A container is `<project>-<service>-<n>`, and either part may hold a hyphen
    (`ibkr_trader-ib-gateway-1`, `social-scraper-db-1`), so the name is matched against
    the projects rather than split. Anything else on the machine is not a collector."""
    units = {"KiB": 1 / 2**20, "MiB": 1 / 2**10, "GiB": 1.0}
    totals: dict[str, float] = {}
    for line in stats.splitlines():
        parts = line.split()
        owner_of = [p for p in projects if parts and parts[0].startswith(f"{p}-")]
        if len(parts) < 2 or not owner_of:
            continue
        for unit, scale in units.items():
            if parts[1].endswith(unit):
                used = float(parts[1].removesuffix(unit)) * scale
                totals[owner_of[0]] = totals.get(owner_of[0], 0.0) + used
    return totals


def probe(root: Path = REPO_ROOT, run: Runner = spawn) -> dict[str, Any]:
    """This machine, as `fleet.py probe` prints it for the machine asking."""
    base = config.home(root)
    collectors, _ = config.declared(base)
    workspace = base.parent
    code, out = run(
        ["docker", "stats", "--no-stream", "--format", "{{.Name}} {{.MemUsage}}"], DOCKER_TIMEOUT
    )
    available = host_memory.available_mb()
    return {
        "host": handoff.this_host(),
        "available_gb": round((available or 0) / 1024, 2),
        "assignment": config.load_assignment(base / config.ASSIGNMENT),
        "measured_gb": container_gb(out, [c.project for c in collectors]) if code == 0 else {},
        "ready": [
            c.project
            for c in collectors
            if (workspace / c.project / ".git").exists()
            and (workspace / c.project / ".env").exists()
        ],
        "kept": keeper_enabled(run),
    }


def keeper_enabled(run: Runner) -> bool | None:
    """Whether `KEEPER` is registered and enabled here; None off Windows, where there is
    no scheduler to ask. A query that finds no task document reads as not kept."""
    if not WINDOWS:
        return None
    _code, out = run(devkit_schtasks.query_xml_argv(KEEPER), SCHTASKS_TIMEOUT)
    registered = devkit_schtasks.parse_task(out)
    return registered is not None and registered.enabled


def machine_from(payload: Mapping[str, Any]) -> Machine:
    """A `Machine` from what a `probe` printed."""
    return Machine(
        host=str(payload["host"]),
        available_gb=float(payload["available_gb"]),
        assignment=dict(payload["assignment"]),
        measured_gb=dict(payload["measured_gb"]),
        ready=frozenset(payload["ready"]),
        kept=payload.get("kept"),
    )


def remote_program(python: str) -> str:
    """The interpreter to start on a peer: the one its record names (`fleet_ssh.Record.python`,
    relative to its home), else `python` on its PATH. A Windows one is spelled with
    backslashes, since sshd hands the line to `cmd.exe`, which reads a `/` as a switch."""
    if not python:
        return "python"
    return python.replace("/", "\\") if python.lower().endswith(".exe") else python


def remote_script(
    host: str, root: Path, script: str, *args: str, record: fleet_ssh.Record | None = None
) -> list[str]:
    """Run a devkit script on `host`, from its checkout under its home: where its record
    says (`devkit`), else the same place as here -- the logins differ, so the homes do --
    with the interpreter its record names (`remote_program`).

    The record's `user` is the login the peer published, passed as `-l` because ssh reads
    a hand-written `Host` entry above devkit's block first: the fleet audit of 2026-12-11
    logged into desktop-900mt6f as `administrator`, whose old checkout had no
    fleet-audit.py, and called the laptop behind while `alexa`'s was current."""
    if record is not None and record.devkit:
        relative = f"{record.devkit}/scripts/{script}"
    else:
        relative = (config.home(root) / "scripts" / script).relative_to(Path.home()).as_posix()
    login = ["-l", record.user] if record is not None and record.user else []
    program = remote_program(record.python if record is not None else "")
    return [*SSH, *login, host, program, relative, *args]


def remote_for(
    host: str, root: Path, script: str, *args: str, facts: fleet_ssh.Known | None = None
) -> list[str]:
    """`remote_script` at the checkout, login and interpreter `host`'s published record
    names."""
    record = facts.records.get(host) if facts else None
    return remote_script(host, root, script, *args, record=record)


def pull_argv(host: str, root: Path, facts: fleet_ssh.Known | None = None) -> list[str]:
    """Fast-forward `host`'s devkit checkout over SSH, now rather than at its own sync.

    Anonymous (`git_trust.anonymous_args`): an SSH login has no credential store, so the
    global `proactiveAuth=basic` that devkit sets ends a bare `git pull` there in
    `remote helper 'https' aborted session` (2026-12-18, desktop-b9fc8vp)."""
    record = facts.records.get(host) if facts else None
    if record is not None and record.devkit:
        relative = record.devkit
    else:
        relative = config.home(root).relative_to(Path.home()).as_posix()
    login = ["-l", record.user] if record is not None and record.user else []
    return [
        *SSH,
        *login,
        host,
        "git",
        "-C",
        relative,
        *git_trust.anonymous_args(),
        "pull",
        "--ff-only",
    ]


def ask(
    host: str, here: str, root: Path, run: Runner, facts: fleet_ssh.Known | None = None
) -> Machine:
    """One machine's `probe`, or the machine with the reason it did not answer, in words
    when ssh's refusal is one `fleet_ssh.diagnose` knows."""
    if host == here:
        return machine_from(probe(root, run))
    facts = facts or fleet_ssh.Known()
    argv = remote_for(host, root, "fleet.py", "probe", facts=facts)
    code, out = run(argv, PROBE_TIMEOUT)
    if code != 0:
        if "can't open file" in out and "fleet.py" in out:
            return Machine(host, error=OUTDATED)
        return Machine(host, error=fleet_ssh.diagnose(out, host, facts) or f"ssh exited {code}")
    try:
        return machine_from(json.loads(out))
    except (ValueError, KeyError, TypeError) as exc:
        return Machine(host, error=f"answered oddly: {exc}"[:120])


def known_here(root: Path) -> fleet_ssh.Known:
    """What this PC knows of its peers' SSH, from devkit's refs and `~/.ssh/config`; none
    of it when that cannot be read."""
    try:
        return fleet_ssh.known(sweep.git_for(config.home(root)))
    except OSError:
        return fleet_ssh.Known()


def workstations(
    root: Path = REPO_ROOT, run: Runner = spawn, facts: fleet_ssh.Known | None = None
) -> tuple[list[str], list[str], str]:
    """The workstations to ask and those Tailscale shows offline, and why `tailscale
    status` could not be read ("" when it was).

    A tailscaled in server mode answers only the account that owns it (`401
    Unauthorized: Tailscale running in server mode`): desktop-900mt6f's belongs to its
    Administrator while its scheduled jobs run as its user, so its fleet audit held that
    PC alone and failed every day (bdee9299, 576c241f). The tunnel still carries SSH, so
    there every PC that published a fleet record (`fleet_ssh`) is asked as if online, and
    one that is off says so by failing its SSH. With no records, this PC alone."""
    code, out = run(["tailscale", "status", "--json"], TAILSCALE_TIMEOUT)
    if code == 0:
        try:
            online, offline = tailnet_hosts(out)
            return online, offline, ""
        except (ValueError, AttributeError):
            said = "its output was not JSON"
    else:
        said = out.strip()[-300:] or f"exit {code}"
    known = known_here(root) if facts is None else facts
    recorded = {handoff.host_key(host) for host in known.records} - {""}
    return sorted(recorded | {handoff.this_host()}), [], said


def survey(
    root: Path = REPO_ROOT, run: Runner = spawn, facts: fleet_ssh.Known | None = None
) -> list[Machine]:
    """Every workstation on the tailnet (`workstations`)."""
    here = handoff.this_host()
    online, offline, _ = workstations(root, run, facts)
    if here not in online:
        online.append(here)
    if facts is None and online != [here]:
        facts = known_here(root)
    return [ask(host, here, root, run, facts) for host in online] + [
        Machine(host, error=OFFLINE) for host in offline
    ]


def footprint(collector: config.Collector, machine: Machine | None = None) -> float:
    """Gigabytes this collector costs a machine: see the module docstring."""
    measured = machine.measured_gb.get(collector.project, 0.0) if machine else 0.0
    return max(measured, collector.memory_gb)


def anomalies(machines: Sequence[Machine], collectors: Sequence[config.Collector]) -> list[str]:
    """What is wrong with the placement. Nothing is said to run nowhere while a machine
    that might run it did not answer: that would be a guess."""
    found = []
    blind = any(m.error for m in machines)
    for collector in collectors:
        runners = [m.host for m in machines if collector.project in m.runs]
        if len(runners) > 1:
            found.append(f"{collector.project} is assigned to {', '.join(runners)}: two writers")
        elif not runners and not blind:
            found.append(f"{collector.project} runs nowhere")
    for machine in machines:
        if machine.kept is False and machine.runs:
            found.append(
                f"{', '.join(machine.runs)} assigned to {machine.host}, whose {KEEPER} job "
                f"is disabled or missing: nothing runs it there"
            )
    return found


def plan(
    machines: Sequence[Machine],
    collectors: Sequence[config.Collector],
    floor: float = FLOOR_GB,
    margin: float = MARGIN_GB,
) -> tuple[Move | None, list[str]]:
    """The one move that best relieves the shortest machine, and why not when there is none."""
    up = [m for m in machines if not m.error]
    short = sorted((m for m in up if m.available_gb < floor), key=lambda m: m.available_gb)
    if not short:
        return None, [f"no machine is below {floor:g} GB"]
    notes: list[str] = []
    for source in short:
        chosen = relieve(source, up, collectors, floor + margin, notes)
        if chosen:
            return chosen, notes
    return None, notes


def relieve(
    source: Machine,
    up: Sequence[Machine],
    collectors: Sequence[config.Collector],
    keep: float,
    notes: list[str],
) -> Move | None:
    """The largest collector `rebalance` may take off `source` to a machine that keeps
    `keep` GB afterwards, the most room first; each one that cannot go is added to `notes`."""
    movable = [c for c in collectors if c.rebalance and c.handoff and c.project in source.runs]
    if not movable:
        notes.append(f"{source.host} is short, but runs nothing `rebalance` may move")
    for collector in sorted(movable, key=lambda c: -footprint(c, source)):
        cost = footprint(collector, source)
        room = [
            m
            for m in up
            if m.host != source.host
            and collector.project in m.ready
            and m.available_gb - cost >= keep
        ]
        if room:
            best = max(room, key=lambda m: m.available_gb)
            return Move(collector.project, source.host, best.host, cost)
        notes.append(
            f"{collector.project} ({cost:.1f} GB) has nowhere to go from {source.host}: "
            f"no machine with its checkout would keep {keep:g} GB"
        )
    return None


def move_argv(project: str, source: str, dest: str, here: str, root: Path) -> list[str]:
    """`collectors.py move` as it has to run: on the machine that owns the collector."""
    args = ("move", project, "--to", dest)
    if source == here:
        return [sweep.console_python(), str(config.home(root) / "scripts" / "collectors.py"), *args]
    return remote_script(source, root, "collectors.py", *args)


def owner(project: str, machines: Sequence[Machine]) -> tuple[str, str]:
    """The machine running `project`, or "" and why no single one can be named."""
    runners = [m.host for m in machines if project in m.runs]
    if len(runners) == 1:
        return runners[0], ""
    if runners:
        return "", f"{project} is assigned to {', '.join(runners)}: settle that first"
    silent = [m.host for m in machines if m.error]
    if silent:
        return "", f"no machine that answered runs {project}; not heard from: {', '.join(silent)}"
    return "", f"no machine runs {project}"


def refusal(project: str, dest: str, machines: Sequence[Machine]) -> str:
    """Why `dest` cannot take `project`, or "". The checkout and its `.env` are looked for
    here because `collectors.py move` stops the collector before the destination is asked
    anything, and a pickup that cannot run leaves it stopped."""
    target = next((m for m in machines if m.host == dest), None)
    if target is None:
        return f"{dest} is not on the tailnet"
    if target.error:
        return f"{dest} cannot take it: {target.error}"
    if project not in target.ready:
        return f"{dest} has no checkout of {project} with a .env"
    return ""


def move(
    project: str,
    to: str,
    machines: Sequence[Machine],
    root: Path = REPO_ROOT,
    mover: Mover = inherit,
) -> int:
    """Hand `project` to `to`, from whichever machine this is."""
    dest = handoff.host_key(to)
    source, why = owner(project, machines)
    if source == dest:
        why = f"{dest} already runs {project}"
    why = why or refusal(project, dest, machines)
    if why:
        print(f"fleet: not moved -- {why}", file=sys.stderr)
        return 1
    return mover(move_argv(project, source, dest, handoff.this_host(), root))


def rebalance(
    machines: Sequence[Machine],
    collectors: Sequence[config.Collector],
    apply: bool,
    root: Path = REPO_ROOT,
    mover: Mover = inherit,
) -> int:
    """Say the move a rebalance would make, and make it with `apply`."""
    chosen, notes = plan(machines, collectors)
    for note in notes:
        print(f"fleet: {note}")
    if chosen is None:
        print("fleet: nothing to move")
        return 0
    print(
        f"fleet: {chosen.project} from {chosen.source} to {chosen.dest} "
        f"frees about {chosen.frees_gb:.1f} GB"
    )
    if not apply:
        print("fleet: nothing done; `--apply` makes this move")
        return 0
    return mover(move_argv(chosen.project, chosen.source, chosen.dest, handoff.this_host(), root))


def render(machines: Sequence[Machine], collectors: Sequence[config.Collector]) -> list[str]:
    """The table `fleet.py` prints, shortest machine first, the silent ones last."""
    lines = []
    for machine in sorted(machines, key=lambda m: (bool(m.error), m.available_gb)):
        if machine.error == OUTDATED:
            lines.append(f"{machine.host:<20} {machine.error}")
        elif machine.error:
            lines.append(f"{machine.host:<20} unreachable: {machine.error}")
            continue
        runs = ", ".join(machine.runs) or "no collectors"
        flag = "  SHORT" if machine.available_gb < FLOOR_GB else ""
        lines.append(f"{machine.host:<20} {machine.available_gb:>5.1f} GB free  {runs}{flag}")
    return lines + [f"problem: {problem}" for problem in anomalies(machines, collectors)]


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    verbs = parser.add_subparsers(dest="verb")
    verbs.add_parser("probe", help="this machine as JSON")
    moving = verbs.add_parser("move", help="hand a collector to a machine, from any machine")
    moving.add_argument("project")
    moving.add_argument("--to", required=True)
    balancing = verbs.add_parser("rebalance", help="the move that relieves the shortest machine")
    balancing.add_argument("--apply", action="store_true", help="make the move")
    verbs.add_parser("join", help="publish this PC for SSH and configure every peer here")
    pulling = verbs.add_parser("pull", help="fast-forward a peer's devkit checkout over SSH")
    pulling.add_argument("host")
    return parser.parse_args(argv)


def report(joined: fleet_ssh.Joined) -> int:
    """Print what a `join` did. Nothing it says is a failure of the command: a key still
    owed is the elevated worker's, and its result reaches the pass."""
    for line in joined.lines:
        print(f"fleet: {line}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    if args.verb == "probe":
        print(json.dumps(probe()))
        return 0
    if args.verb == "join":
        devkit = config.home(REPO_ROOT)
        git = sweep.git_for(devkit)
        joined = fleet_ssh.join(devkit, git)
        if named := session_sync.join(git):
            joined.lines.append(named)
        return report(joined)
    if args.verb == "pull":
        return inherit(pull_argv(args.host, REPO_ROOT, known_here(REPO_ROOT)))
    collectors, errors = config.declared(config.home(REPO_ROOT))
    for error in errors:
        print(f"fleet: {error}", file=sys.stderr)
    machines = survey()
    if args.verb == "move":
        return move(args.project, args.to, machines)
    if args.verb == "rebalance":
        return rebalance(machines, collectors, args.apply)
    print("\n".join(render(machines, collectors)))
    if kept := session_sync.last_report(config.home(REPO_ROOT)):
        print(kept)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
