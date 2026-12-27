#!/usr/bin/env python3
"""Which agent sessions were open when the desk last closed.

`resume-sessions.py` opens with those ticked, the way a browser reopens the tabs it had.
Nothing else on this machine can answer that, because nothing records a window closing:
the transcripts say when a session last *worked*, and an idle tab that stayed open all
day reads the same as one closed at lunch. A reboot leaves no trace at all.

**So the answer is read off the sessions while they are alive, not when they die.**
`tray.py` calls `note_open_sessions` on its poll, which stamps every running session with
the time it was seen. Closing a window, a reboot, a blue screen and a power cut all look
the same from here -- a group of sessions that stopped being seen -- and only the last
two could never have been caught by anything that runs at close. The tray rather than a
scheduled job because this is one directory read: a job every minute would be a process,
a window to keep hidden and a ledger event, for each of 1,440 reads a day. It also means
the record starts at logon with no installer of its own.

**The last close is a group, found by `closed_batch`.** Of the sessions no longer running,
it is the newest last-seen time and everything within `CLOSED_TOGETHER` of it. Taking the
group rather than "everything that is gone" is what makes a tab you closed on Tuesday stay
closed, and it needs no notion of a shutdown: one terminal closed while another stays up
is a close too, and a session already resumed is running, so it drops out by itself.

**Only a session typed into a terminal is tracked** (`is_desk_session`): interactive, and
started from the `cli` entrypoint rather than through the SDK. Everything else still counts
as *running* in `running_ids`, so a resume cannot open a second window on one.

**`~/.claude/sessions/<pid>.json` is the CLI's own file and undocumented**, so every field
is read defensively, and a registry that moves means no group, which the caller answers
with the recency list it always drew. A file can outlive its process, and after a reboot
a pid names something else entirely, which is why a row is matched on **pid and creation
time**: `procStart` is a FILETIME, and the table in `win_process_table.py` has the same
number. Codex keeps no such record, so its sessions are listed and never ticked.

Pure over its inputs and tested in `tests/test_closed_sessions.py`.
"""

from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Iterable, Mapping
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness_state
import win_process_table

# How long after the last session the others count as closed with it. The poll is two
# minutes, so one window closing lands on one stamp; this is for the second window closed
# on the way to a reboot. An unrelated tab inside it costs one untick; a real one outside
# it costs finding it in the list, so the margin leans towards ticking.
CLOSED_TOGETHER = 300.0

# Long enough to survive a holiday, short enough that the file stays a few kilobytes.
KEEP_SECONDS = 30 * 86_400

# `procStart` and the table's creation time are the same clock read two ways.
START_SLACK = 2.0

# `harness_state`'s resolution of whose `logs/`, for its reason: a box's own disappears.
LEDGER = harness_state.STATE_DIR.parent / "open-sessions.json"

Entry = Mapping[str, object]
Starts = Mapping[int, float]


def registry_dir(config_dir: str | None = None) -> Path:
    """Where the Claude CLI lists its running sessions, one `<pid>.json` each."""
    base = config_dir or os.environ.get("CLAUDE_CONFIG_DIR", "")
    return (Path(base) if base else Path.home() / ".claude") / "sessions"


def read_registry(directory: Path) -> list[Entry]:
    """Every readable entry. A file being written right now is skipped, not fatal."""
    entries: list[Entry] = []
    for path in sorted(directory.glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(record, dict) and record.get("sessionId") and record.get("pid"):
            entries.append(record)
    return entries


def process_starts() -> dict[int, float] | None:
    """Every process's creation time by pid, or None where the table cannot be read."""
    rows, _why = win_process_table.read(command_line=lambda _pid: "")
    return None if rows is None else {row.pid: row.created for row in rows}


def is_running(entry: Entry, starts: Starts) -> bool:
    """Whether this entry's own process is up, not merely something with its pid."""
    pid = entry.get("pid")
    if pid not in starts:
        return False
    created = starts[pid]  # type: ignore[index]  # membership was tested on this object
    try:
        recorded = (int(str(entry["procStart"])) - win_process_table.EPOCH_AS_FILETIME) / 1e7
    except (KeyError, ValueError):
        return True  # no start time to compare, so the pid is all there is
    return not created or abs(created - recorded) <= START_SLACK


def is_desk_session(entry: Entry) -> bool:
    """A session a person opened in a terminal: see the module docstring."""
    return entry.get("kind") == "interactive" and entry.get("entrypoint") == "cli"


def load_seen(path: Path) -> dict[str, float]:
    """`{session id: when it was last seen running}`; empty when there is no usable file."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(key): float(value) for key, value in data.items() if _is_number(value)}


def _is_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def save_seen(path: Path, seen: Mapping[str, float]) -> None:
    """Replace the file whole: a reboot can land in the middle of this write."""
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".tmp")
    partial.write_text(json.dumps(seen, indent=0, sort_keys=True), encoding="utf-8")
    os.replace(partial, path)


def observed(seen: Mapping[str, float], open_ids: Iterable[str], now: float) -> dict[str, float]:
    """`seen` after one look: `open_ids` stamped `now`, anything past `KEEP_SECONDS` gone."""
    kept = {key: value for key, value in seen.items() if now - value <= KEEP_SECONDS}
    kept.update(dict.fromkeys(open_ids, now))
    return kept


def note_open_sessions(
    path: Path = LEDGER,
    registry: Path | None = None,
    starts: Starts | None = None,
    now: float | None = None,
) -> int:
    """One observation, for the tray's poll. How many sessions were seen.

    Never raises what a full disk or a locked file can raise: the caller is a message loop
    with no console, and a record that misses one poll loses nothing.

    An unread process table records nothing, rather than taking the registry at its word:
    a stale file would keep a dead session stamped, and it would never read as closed.
    """
    table = process_starts() if starts is None else starts
    if table is None:
        return 0
    entries = read_registry(registry_dir() if registry is None else registry)
    open_ids = [
        str(entry["sessionId"])
        for entry in entries
        if is_desk_session(entry) and is_running(entry, table)
    ]
    if not open_ids:
        return 0
    stamp = time.time() if now is None else now
    try:
        save_seen(path, observed(load_seen(path), open_ids, stamp))
    except OSError:
        return 0
    return len(open_ids)


def running_ids(registry: Path | None = None, starts: Starts | None = None) -> set[str]:
    """Every session running now, of any kind: what a resume must not open twice.

    No table means trusting the registry: this only hides rows, and the opposite guess
    would tick a session that is open in another window.
    """
    entries = read_registry(registry_dir() if registry is None else registry)
    table = process_starts() if starts is None else starts
    return {
        str(entry["sessionId"]) for entry in entries if table is None or is_running(entry, table)
    }


def closed_batch(seen: Mapping[str, float], running: Iterable[str]) -> set[str]:
    """The sessions that closed together most recently: see the module docstring."""
    gone = {key: value for key, value in seen.items() if key not in set(running)}
    if not gone:
        return set()
    newest = max(gone.values())
    return {key for key, value in gone.items() if newest - value <= CLOSED_TOGETHER}
