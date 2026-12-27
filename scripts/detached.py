#!/usr/bin/env python3
"""Run a long command outside the session that asked for it, and wait for it from inside.

c42642d0: on 2026-12-27 an after-merge session ran ibkr_trader's database migration as a
background command. 28 minutes in, Claude Code stopped it "because the system is running
low on memory". The kill left the script no chance to roll back, so the database stayed
down with nobody bringing it back. What a session starts is the session's to lose, so a
command that must reach its end is started here instead:

    detached.py start NAME -- COMMAND...     # returns once the command runs
    detached.py wait NAME [--minutes N]      # exits with the command's own exit code

`start` launches a supervisor (`supervise`) outside the session's job object and process
tree. It runs the command in the directory `start` was given in, and records its output
and exit code under `logs/detached/NAME/` in this checkout. `wait` only reads that record,
so losing a wait loses nothing: give it again. `rule` is what a session is told about it
(`after_merge.task_prompt`, `after_merge.failure_prompt`).

The PC does not go to sleep by itself while a command runs (`keeping_awake`). Someone
choosing Sleep still puts it to sleep, as on 2026-12-27, when that cut a download short
(ea817e79): it is their PC, so a command has to survive the network going away.

`wait` exits 75 when the command still runs after `--minutes`, 70 when its supervisor is
gone and recorded no end, and 2 when no command has that name.

Stdlib only. Tested in `tests/test_detached.py`.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "hooks"))
import sibling_pins
import sweep

REPO_ROOT = Path(__file__).resolve().parents[1]
JOBS = Path("logs") / "detached"
STATE, OUTPUT = "state.json", "output.log"

STILL_RUNNING = 75
LOST = 70
UNKNOWN = 2
CANNOT_RUN = 127  # a shell's own code for a program it could not start

# Under `fix_reports.TASK_HOLD`, past which a session quiet on a background task is read
# as dead. A command that outlasts it is waited for again.
WAIT_MINUTES = 120.0
POLL_SECONDS = 5.0
# How long a supervisor has to say it runs: generous, since Python starts slowly on a busy PC.
START_SECONDS = 60.0
TAIL_LINES = 40

NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,62}")
NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)
# Out of the job object Claude Code runs a session's commands in.
BREAKAWAY: int = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0)
# `SetThreadExecutionState`'s flags.
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x1


def rule(python: str) -> str:
    """What a session with a long command to run is told."""
    tool = f'"{python}" "{Path(__file__).resolve()}"'
    return (
        "A command that may take more than ten minutes, or that stops a service or moves data "
        "while it runs, never runs as this session's own background command, whatever the task "
        "says: Claude Code stops one when the PC runs low on memory, and it gets no chance to "
        f"undo what it had begun. From the directory it has to run in, give {tool} start NAME -- "
        "COMMAND, with a short name of your own, which returns at once. Then run "
        f"{tool} wait NAME with run_in_background and end your turn. The wait prints the end of "
        f"the output and exits with the command's own code; {STILL_RUNNING} means it still runs, "
        "so wait again. A notice that the wait was stopped says nothing about the command, "
        "which goes on: give the wait again, and never start it again. "
    )


def job_dir(name: str, root: Path = REPO_ROOT) -> Path:
    return root / JOBS / name


def read_state(name: str, root: Path = REPO_ROOT) -> dict:
    """What the supervisor recorded; {} when there is none, or it is being written now."""
    try:
        data = json.loads((job_dir(name, root) / STATE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def running(state: dict) -> bool:
    return "pid" in state and "code" not in state and sibling_pins.pid_alive(int(state["pid"]))


def tail(name: str, root: Path = REPO_ROOT) -> str:
    try:
        text = (job_dir(name, root) / OUTPUT).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return "\n".join(text.splitlines()[-TAIL_LINES:])


def request_power(flags: int) -> None:
    """Tell Windows what this thread needs, until it says otherwise or ends."""
    if sys.platform == "win32":
        ctypes.windll.kernel32.SetThreadExecutionState(ctypes.c_uint32(flags))


@contextlib.contextmanager
def keeping_awake() -> Iterator[None]:
    """Hold off the PC's idle sleep, and leave the display to go dark as it would."""
    request_power(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
    try:
        yield
    finally:
        request_power(ES_CONTINUOUS)


def supervise(where: Path, cwd: Path, argv: list[str], run: str) -> int:
    """Run `argv` to its end, its output and its exit code recorded in `where`."""
    state = {"run": run, "argv": argv, "cwd": str(cwd), "pid": os.getpid(), "started": time.time()}
    record = where / STATE
    with keeping_awake(), (where / OUTPUT).open("wb") as sink:
        record.write_text(json.dumps(state, indent=2), encoding="utf-8")
        try:
            code = subprocess.run(
                [shutil.which(argv[0]) or argv[0], *argv[1:]],
                cwd=cwd,
                env={**os.environ, "PYTHONUNBUFFERED": "1"},
                stdin=subprocess.DEVNULL,
                stdout=sink,
                stderr=subprocess.STDOUT,
                creationflags=NO_WINDOW,
                check=False,
            ).returncode
        except OSError as exc:
            sink.write(f"could not start {argv[0]}: {exc}\n".encode())
            code = CANNOT_RUN
    record.write_text(json.dumps({**state, "code": code, "ended": time.time()}, indent=2), "utf-8")
    return code


def _launch(argv: list[str]) -> None:
    """Start the supervisor outside this process's job, or inside where the job forbids it."""
    for last, leaving in ((False, BREAKAWAY), (True, 0)):
        try:
            subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=NO_WINDOW | leaving,
                start_new_session=os.name != "nt",
                close_fds=True,
            )
            return
        except PermissionError:
            if last:
                raise
            print("detached: this PC keeps the command in the session's job", file=sys.stderr)


def start(name: str, argv: list[str], cwd: Path, root: Path = REPO_ROOT) -> int:
    if running(read_state(name, root)):
        print(f"detached: {name} is already running; wait for it", file=sys.stderr)
        return 1
    where, run = job_dir(name, root), uuid.uuid4().hex
    where.mkdir(parents=True, exist_ok=True)
    head = [sweep.console_python(), str(Path(__file__).resolve()), "supervise", name]
    _launch([*head, "--run", run, "--root", str(root), "--cwd", str(cwd), "--", *argv])
    until = time.monotonic() + START_SECONDS
    while read_state(name, root).get("run") != run:
        if time.monotonic() >= until:
            print(f"detached: {name} did not start in {START_SECONDS:.0f}s", file=sys.stderr)
            return 1
        time.sleep(0.05)
    print(f"detached: {name} runs, output in {where / OUTPUT}")
    return 0


def wait(name: str, minutes: float, root: Path = REPO_ROOT, poll: float = POLL_SECONDS) -> int:
    """Until the command ends or `minutes` pass: the exit code this module's header gives."""
    until = time.monotonic() + minutes * 60
    if not (job_dir(name, root) / STATE).exists():
        print(f"detached: no command was started as {name}", file=sys.stderr)
        return UNKNOWN
    while True:
        state = read_state(name, root)
        if "code" in state:
            said, code = f"exited {state['code']}", int(state["code"])
            break
        # Read again before it is called lost: it may have ended between the two looks.
        if state and not running(state) and "code" not in read_state(name, root):
            said = "its supervisor is gone and recorded no end; the command may still be running"
            code = LOST
            break
        if time.monotonic() >= until:
            said, code = f"still running after {minutes:g} minutes; wait again", STILL_RUNNING
            break
        time.sleep(poll)
    print(f"{tail(name, root)}\ndetached: {name}: {said} ({job_dir(name, root) / OUTPUT})")
    return code


def _name(text: str) -> str:
    if not NAME.fullmatch(text):
        raise argparse.ArgumentTypeError("a name is lowercase letters, digits, '.', '_' and '-'")
    return text


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    begin = commands.add_parser("start", help="run a command outside this session: NAME -- CMD")
    begin.add_argument("name", type=_name)
    waits = commands.add_parser("wait", help="until it ends, exiting with its code")
    waits.add_argument("name", type=_name)
    waits.add_argument("--minutes", type=float, default=WAIT_MINUTES)
    inner = commands.add_parser("supervise", help="what `start` launches; not for use by hand")
    inner.add_argument("name", type=_name)
    inner.add_argument("--run", required=True)
    inner.add_argument("--root", type=Path, required=True)
    inner.add_argument("--cwd", type=Path, required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    given = list(sys.argv[1:] if argv is None else argv)
    at = given.index("--") if "--" in given else len(given)
    parser = build_parser()
    args, command = parser.parse_args(given[:at]), given[at + 1 :]
    if args.command == "wait":
        return wait(args.name, args.minutes)
    if not command:
        parser.error("no command: give it after --")
    if args.command == "start":
        return start(args.name, command, Path.cwd())
    return supervise(job_dir(args.name, args.root), args.cwd, command, args.run)


if __name__ == "__main__":
    sys.exit(main())
