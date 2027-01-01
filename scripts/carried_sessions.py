#!/usr/bin/env python3
"""Whether another PC went on with the session a worktree here belongs to.

agent-terminal carries a Claude session between PCs: its conversation, its worktree and its
uncommitted files, left on an always-on PC over SFTP (`Carrying on at another PC` in its
README). So one worktree and one branch can stand on two PCs at the same path, and one of
them is older. To git the older copy looks like any quiet tree of unpushed work, and the
reaper asks a fixer to commit and push exactly that. `gone_on` is what everything here that
ships, rescues or reuses a tree asks first:

- the reaper, before it names a tree for `fix_stranded.py` to file (`session_trees.py`);
- the shipping of an intent (`fix_loop.why_held`, `fix-pass-watchdog.ship_rescues`);
- a fixer sent to a PR's own tree (`fix_trees.existing_tree`, `fix_loop._judge_session`);
- the box tier's stranded verdict and `rescue` (`worktree.py`).

**Which copy is older is agent-terminal's to say, and it does.** Each save of a session has
a version and names every version it came from. This PC's last is in `carry.json`; the other
PCs' are in the store, `machines/<pc>.json`. One that names ours among its ancestors went on
from it (`OLDER`); one that does not, and that ours does not name, went on beside it
(`BESIDE`), which only the person can settle, in the app. No lock says any of this: only
the trees the app cut are locked, and the copy on the PC a session started on is not.

**A store that cannot be read is an answer, `UNKNOWN`, and holds the tree** -- but only a
tree `carry.json` names, so a PC that carries nothing never waits on the network.

**What was once older stays older** (`remembered`). A PC whose tab is closed leaves the
store, so after a session was finished elsewhere nothing there says this copy is behind.
`session_sync.py` reads the store on every pass of the after-merge job and writes down each
session it finds older here, by this PC's version: once the app takes the session up again
the version changes, and the note no longer applies.

Read-only: nothing here writes to the store, or to anything of agent-terminal's.

Stdlib plus `sweep`. Tested in `tests/test_carried_sessions.py`.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "hooks"))
import projects_root
import sweep
import worktree_tiers as wt

REPO_ROOT = Path(__file__).resolve().parents[1]

# agent-terminal's own names (`settings.py`, `carry_store.py`, `carry.py` there).
HOST_FILE = "sync-host.txt"
HOST_ENV = "AGENT_TERMINAL_SYNC_HOST"
KNOWN_FILE = "carry.json"
STORE = ".agent-terminal-sync"
SCHEMA = 1
HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]*")

# What `session_sync.py` leaves in devkit's checkout: the last look at the store, and the
# sessions found older here.
STATE = Path("logs") / "session-sync.json"

CONNECT_SECONDS = 10
READ_SECONDS = 90
# One reading serves a pass: the reaper asks about each tree in turn.
CACHE_SECONDS = 60.0

OLDER = "older"
BESIDE = "beside"
BUSY = "busy"
UNKNOWN = "unknown"

Run = Callable[..., Any]  # `sweep.run_bounded`


# --- this PC ----------------------------------------------------------------------------


def data_dir(env: Mapping[str, str] = os.environ) -> Path:
    """agent-terminal's data directory (`settings.default_data_dir` there)."""
    base = env.get("LOCALAPPDATA")
    return (Path(base) if base else Path.home() / "AppData" / "Local") / "AgentTerminal"


def sync_host(data: Path | None = None, env: Mapping[str, str] = os.environ) -> str:
    """Where this PC leaves its sessions: an SSH name, a folder, or "" for nowhere."""
    if named := env.get(HOST_ENV, "").strip():
        return named
    try:
        return ((data or data_dir()) / HOST_FILE).read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeDecodeError):
        return ""


def this_machine() -> str:
    """This PC's name as its files in the store carry it."""
    return re.sub(r"[^A-Za-z0-9_-]", "-", socket.gethostname()) or "unnamed"


def is_folder(where: str) -> bool:
    return "/" in where or "\\" in where


def is_here(where: str) -> bool:
    """Whether this PC is the one that keeps the store."""
    return where.casefold() == this_machine().casefold()


@dataclass(frozen=True)
class Mine:
    """One session as this PC last saved or took it, in a worktree of its own."""

    session: str
    version: str
    ancestry: frozenset[str]
    tree: str


def mine(data: Path | None = None) -> tuple[list[Mine], str]:
    """This PC's carried sessions, and why they could not be read ("" when they could). A
    session with no `work` sits in a main checkout, which is not carried."""
    path = (data or data_dir()) / KNOWN_FILE
    try:
        rows = json.loads(path.read_bytes())
        found = []
        for session, row in rows.items():
            entry = row["entry"]
            tree = entry["tab"].get("cwd")
            if not entry.get("work") or not tree:
                continue
            version, ancestry = str(entry["version"]), frozenset(entry["ancestry"])
            found.append(Mine(session, version, ancestry, str(tree)))
    except FileNotFoundError:
        return [], ""
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return [], f"{path} is not as devkit reads it: {type(exc).__name__}: {exc}"
    return found, ""


# --- the store --------------------------------------------------------------------------


@dataclass(frozen=True)
class Reading:
    """The store as one look found it. `problem` is why it could not be read."""

    problem: str = ""
    indexes: Mapping[str, Any] = field(default_factory=dict)  # by the PC's name
    free_mb: int | None = None
    store_bytes: int = 0


def batch(folder: str) -> str:
    """The SFTP commands of one look. Each may fail alone (`-`), as before any PC has
    saved there is nothing to list."""
    return "\n".join(
        (
            "-df",
            f"-ls -ln {STORE}/machines/*.json",
            f"-ls -ln {STORE}/blobs/*/*/*",
            f'-get {STORE}/machines/*.json "{folder}"',
            "",
        )
    )


def parse_listing(printed: str) -> tuple[int | None, dict[str, int]]:
    """`(free megabytes, {path in the store: bytes})` from what `batch` printed: `df`'s one
    row of kilobytes, and `ls -ln`'s nine columns."""
    free: int | None = None
    sizes: dict[str, int] = {}
    for line in printed.splitlines():
        if line.startswith("sftp>"):
            continue
        parts = line.split(None, 8)
        if len(parts) == 9 and parts[0].startswith("-") and parts[4].isdigit():
            sizes[parts[8]] = int(parts[4])
        elif free is None and len(parts) == 5 and all(part.isdigit() for part in parts[:4]):
            free = int(parts[2]) // 1024
    return free, sizes


def _load(folder: Path) -> dict[str, Any]:
    """Each PC's index in `folder`, by its name; None for one that is not JSON."""
    found: dict[str, Any] = {}
    for path in folder.glob("*.json"):
        try:
            found[path.stem] = json.loads(path.read_bytes())
        except (OSError, ValueError):
            found[path.stem] = None
    return found


def read_folder(root: Path) -> Reading:
    """The store as the PC that keeps it sees it, or on a drive this PC can open."""
    try:
        free = int(shutil.disk_usage(root.parent).free // (1024 * 1024))
        size = sum(path.stat().st_size for path in root.rglob("*") if path.is_file())
        return Reading("", _load(root / "machines"), free, size)
    except OSError as exc:
        return Reading(f"{root}: {exc}")


def reason(done: Any, host: str) -> str:
    """Why an `sftp` failed: its last line that is no `**` notice of OpenSSH's own."""
    said = [line for line in (done.stderr or "").splitlines() if line.strip()]
    said = [line for line in said if not line.startswith("**")]
    return f"{host}: {said[-1].strip() if said else f'sftp exited {done.returncode}'}"


def sftp(host: str, commands: str, run: Run | None = None, user: str = "") -> Any:
    """Run a batch against `host`, by this PC's own SSH configuration and keys, never
    asking for a password. `user` is a login that overrides the configuration's."""
    options = ["-q", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={CONNECT_SECONDS}"]
    if user:
        options += ["-o", f"User={user}"]
    with tempfile.TemporaryDirectory(prefix="devkit-sftp-") as scratch:
        script = Path(scratch) / "batch"
        script.write_text(commands, encoding="utf-8")
        argv = ["sftp", *options, "-b", str(script), host]
        return (run or sweep.run_bounded)(argv, READ_SECONDS)


def read_store(where: str, run: Run | None = None) -> Reading:
    """One look at the store `where` names (`sync_host`)."""
    if is_folder(where):
        return read_folder(Path(where))
    if is_here(where):
        return read_folder(Path.home() / STORE)
    if not HOST.fullmatch(where):
        return Reading(f"{where!r} is not an SSH host")
    with tempfile.TemporaryDirectory(prefix="devkit-carry-") as scratch:
        folder = Path(scratch)
        try:
            done = sftp(where, batch(folder.as_posix()), run)
        except OSError as exc:
            return Reading(f"{where}: {exc}")
        if done.returncode != 0:
            return Reading(reason(done, where))
        free, sizes = parse_listing(done.stdout or "")
        indexes = _load(folder)
    listed = {Path(path).stem for path in sizes if path.endswith(".json")}
    if not listed <= set(indexes):
        # One missing would read as a PC that carries nothing.
        return Reading(f"{where}: could not read every PC's sessions", {}, free)
    return Reading("", indexes, free, sum(sizes.values()))


# --- which copy is older ----------------------------------------------------------------


@dataclass(frozen=True)
class Gone:
    """Why the copy here is not one to act on."""

    kind: str
    text: str


def _relation(me: Mine, pc: str, row: Mapping[str, Any], working: bool) -> Gone | None:
    """What another PC's version of `me`, its `row`, makes of the copy here."""
    if row["version"] == me.version:
        return Gone(BUSY, f"{pc} is at work on its session now") if working else None
    if me.version in row["ancestry"]:
        return Gone(OLDER, f"{pc} went on with its session, so this copy is the older")
    if row["version"] in me.ancestry:
        return None
    return Gone(BESIDE, f"{pc} went on with its session too, and neither copy has the other's")


def _against(me: Mine, pc: str, index: Any) -> Gone | None:
    """What one other PC's index says of `me`; a session is in an index once at most."""
    try:
        if index["schema"] != SCHEMA:
            raise ValueError(f"schema {index['schema']}")
        working = me.session in index.get("working", [])
        rows = [row for row in index["entries"] if row["session_id"] == me.session]
        return _relation(me, pc, rows[0], working) if rows else None
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        said = f"{pc}'s sessions are not as devkit reads them ({type(exc).__name__}: {exc})"
        return Gone(UNKNOWN, f"no telling whether another PC went on with its session: {said}")


def compare(me: Mine, indexes: Mapping[str, Any], here: str = "") -> Gone | None:
    """What the other PCs' indexes say of `me`, the most certain answer first."""
    here = here or this_machine()
    found = [
        gone
        for pc, index in sorted(indexes.items())
        if pc.casefold() != here.casefold() and (gone := _against(me, pc, index))
    ]
    ranks = (OLDER, BESIDE, BUSY, UNKNOWN)
    return min(found, key=lambda gone: ranks.index(gone.kind), default=None)


def read_state(devkit_dir: Path | None = None) -> dict[str, Any]:
    """What `session_sync.py` last wrote; {} when there is none."""
    root = devkit_dir or projects_root.source_checkout(REPO_ROOT)
    try:
        state = json.loads((root / STATE).read_bytes())
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def remembered(me: Mine, state: Mapping[str, Any]) -> Gone | None:
    """What an earlier look found of `me`, while this PC still has the version it judged."""
    notes = state.get("older")
    note = notes.get(me.session) if isinstance(notes, dict) else None
    if not isinstance(note, dict) or note.get("version") != me.version:
        return None
    return Gone(str(note.get("kind")), str(note.get("text")))


_cache: dict[str, tuple[float, Reading]] = {}


def _cached(where: str) -> Reading:
    held = _cache.get(where)
    if held is None or time.monotonic() - held[0] > CACHE_SECONDS:
        held = _cache[where] = (time.monotonic(), read_store(where))
    return held[1]


def gone_on(
    tree: Path | str,
    data: Path | None = None,
    read: Callable[[str], Reading] = _cached,
    state: Mapping[str, Any] | None = None,
) -> Gone | None:
    """Why the worktree `tree` is not this PC's to ship, rescue or hand a fixer, or None.

    None for a tree in no carried session, which costs a read of one local file."""
    where = sync_host(data)
    sessions = [me for me in mine(data)[0] if wt.same_dir(me.tree, tree)] if where else []
    if not sessions:
        return None
    notes = read_state() if state is None else state
    reading = read(where)
    unread = Gone(
        UNKNOWN, f"no telling whether another PC went on with its session: {reading.problem}"
    )
    for me in sessions:
        live = unread if reading.problem else compare(me, reading.indexes)
        if live is None or live.kind == UNKNOWN:
            live = remembered(me, notes) or live
        if live is not None:
            return live
    return None


def holds_own(tree: Path | str, run: Run | None = None) -> bool:
    """Whether `tree` has anything origin lacks: an uncommitted file, or a commit on no
    branch there. True when git cannot say."""
    git = ["git", "-C", str(tree)]
    run = run or sweep.run_bounded
    status = run([*git, "status", "--porcelain"], READ_SECONDS)
    if status.returncode != 0 or (status.stdout or "").strip():
        return True
    ahead = run([*git, "rev-list", "--count", "HEAD", "--not", "--remotes=origin"], READ_SECONDS)
    return ahead.returncode != 0 or (ahead.stdout or "").strip() != "0"


def not_for_a_fixer(tree: Path | str) -> str:
    """Why no fixer may work in `tree`, or "". A clean one whose commits are all on origin
    may be used whoever went on with it: the fixer starts from origin's head there, and
    nothing of the older copy is left to ship."""
    gone = gone_on(tree)
    return gone.text if gone is not None and holds_own(tree) else ""


def older_now(sessions: Iterable[Mine], reading: Reading, state: Mapping[str, Any]) -> dict:
    """The notes `remembered` reads, after a look: each session found older or beside,
    and each found so before whose version here has not changed."""
    notes: dict[str, dict[str, str]] = {}
    for me in sessions:
        gone = compare(me, reading.indexes)
        if gone is None or gone.kind not in (OLDER, BESIDE):
            gone = remembered(me, state)
        if gone is not None:
            notes[me.session] = {"version": me.version, "kind": gone.kind, "text": gone.text}
    return notes
