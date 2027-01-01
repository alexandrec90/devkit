"""Measure for checks/carried-sessions-fit.toml: does devkit fit sessions carried between PCs?

Prints four `name = value` lines:

- `sync_host_set`: 1 when this PC's `sync-host.txt` names a PC;
- `older_copies_offered`: worktrees the last reap report offers for rescue although another
  PC's index in the store says it went on with that worktree's session;
- `carry_refs_on_origin`: `refs/agent-terminal/*` refs on the origin of any project here;
- `hours_since_look`: hours since devkit last recorded a look at the always-on PC.

Deliberately shares no code with what it judges, and reads the store for itself. A reading
that could not be had is left out, which `acceptance.py` reads as a miss. Stdlib only:
it runs with the machine's Python.
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
STORE = ".agent-terminal-sync"
OFFERED = re.compile(
    r"^session tree \S+: (?:no PR holds its commits, and it has been quiet"
    r"|it holds work saved nowhere else, untouched) .* -- kept: (?P<path>.+)$",
    re.MULTILINE,
)


def spawn(argv: list[str]) -> tuple[int, str]:
    try:
        done = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
            creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""
    return done.returncode, done.stdout


def data_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    return (Path(base) if base else Path.home() / "AppData" / "Local") / "AgentTerminal"


def sync_host(folder: Path) -> str:
    try:
        return (folder / "sync-host.txt").read_text(encoding="utf-8-sig").strip()
    except OSError:
        return ""


def main_checkout(checkout: Path) -> Path:
    """The checkout `checkout` is a worktree of: devkit's jobs write their logs there."""
    code, out = spawn(["git", "-C", str(checkout), "worktree", "list", "--porcelain"])
    first = out.splitlines()[0] if code == 0 and out else ""
    return Path(first.removeprefix("worktree ")) if first else checkout


def indexes(host: str) -> list[dict] | None:
    """Every other PC's index in the store; None when it could not be read."""
    with tempfile.TemporaryDirectory() as scratch:
        folder = Path(scratch)
        if host.casefold() == socket.gethostname().casefold():
            folder = Path.home() / STORE / "machines"
        else:
            batch = folder / "batch"
            batch.write_text(
                f'-get {STORE}/machines/*.json "{folder.as_posix()}"\n', encoding="utf-8"
            )
            options = ["-q", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20"]
            if spawn(["sftp", *options, "-b", str(batch), host])[0] != 0:
                return None
        try:
            found = [json.loads(p.read_bytes()) for p in folder.glob("*.json")]
        except (OSError, ValueError):
            return None
    return [one for one in found if str(one.get("machine")) != socket.gethostname()]


def went_on(mine: dict, others: list[dict]) -> bool:
    """Whether another PC's version of a session follows this PC's."""
    entry = mine["entry"]
    return any(
        other["session_id"] == entry["session_id"] and entry["version"] in other["ancestry"]
        for index in others
        for other in index.get("entries", [])
    )


def older_trees(folder: Path, others: list[dict]) -> set[str]:
    try:
        known = json.loads((folder / "carry.json").read_bytes())
    except (OSError, ValueError):
        return set()
    return {
        os.path.normcase(str(Path(one["entry"]["tab"]["cwd"])))
        for one in known.values()
        if one["entry"]["tab"].get("cwd") and went_on(one, others)
    }


def refs_on_origin(root: Path, names: list[str], run: Callable = spawn) -> int | None:
    """agent-terminal's refs on the origins of the checkouts under `root`; None when none
    of them answered."""

    def ask(name: str) -> int | None:
        argv = ["git", "-C", str(root / name), "ls-remote", "origin", "refs/agent-terminal/*"]
        code, out = run(argv)
        return len(out.splitlines()) if code == 0 else None

    here = [name for name in names if (root / name / ".git").exists()]
    with ThreadPoolExecutor(max_workers=6) as pool:
        counts = [count for count in pool.map(ask, here) if count is not None]
    return sum(counts) if counts else None


def last_look(checkout: Path) -> float | None:
    """When devkit last looked at the always-on PC; None when it never has."""
    try:
        state = json.loads((checkout / "logs" / "session-sync.json").read_bytes())
        return float(state["checked"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def main() -> int:
    checkout = main_checkout(Path(__file__).resolve().parents[1])
    folder = data_dir()
    host = sync_host(folder)
    print(f"sync_host_set = {int(bool(host))}")
    others = indexes(host) if host else None
    try:
        report = (checkout / "logs" / "reap-stale.log").read_text(encoding="utf-8")
    except OSError:
        report = None
    if others is not None and report is not None:
        older = older_trees(folder, others)
        offered = [os.path.normcase(str(Path(p.strip()))) for p in OFFERED.findall(report)]
        print(f"older_copies_offered = {sum(path in older for path in offered)}")
    names = tomllib.loads((checkout / "projects.toml").read_text(encoding="utf-8"))["projects"]
    if (refs := refs_on_origin(checkout.parent, names)) is not None:
        print(f"carry_refs_on_origin = {refs}")
    if (looked := last_look(checkout)) is not None:
        print(f"hours_since_look = {(time.time() - looked) / 3600:.2f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
