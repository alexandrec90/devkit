#!/usr/bin/env python3
"""The always-on PC that keeps every PC's Claude sessions: named here, and watched.

agent-terminal leaves each PC's sessions on one that stays on, over SFTP
(`carried_sessions.py` says what for). It learns which from `sync-host.txt` in its data
directory, and nothing wrote that file on a new PC. `devkit-after-merge` runs this on every
PC, right after `fleet_ssh.join` has made the peers reachable, and `fleet.py join` runs
`adopt` by hand:

- **The name is copied from a peer, over SFTP** (`adopt`), when this PC has none. This
  repository is public, `projects.toml` and the fleet's refs with it, so the name is in
  neither: each PC's own file is the only place it is kept. A peer's name is taken only if
  it is a PC of the fleet, since any other is one only that peer's SSH configuration
  knows, and only if no two peers disagree. A file that is there is never touched.
- **The PC is looked at on every pass** (`look`): one SFTP batch says whether it answers,
  how much disk it has left, how big the store is, and which sessions went on elsewhere
  (`carried_sessions.older_now`). Not reached for `DOWN_AFTER`, or with less disk than
  `LOW_DISK_MB`, it is a finding, retired by the pass that finds it no longer true.

**The store is only ever read.** agent-terminal deletes from it what no PC names any more,
and a file removed under it is a conversation some PC can no longer open.

A PC that is itself off the network says nothing about the other one, so its look is
skipped (`offline_here`), and the day is counted over looks no more than `GAP` apart: a
laptop shut for a weekend has not watched anything for two days.

Tested in `tests/test_session_sync.py`.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import carried_sessions as carried
import collector_handoff as handoff
import fix_findings
import fleet_ssh
import job_claims
import tailnet_peers

triage = fix_findings.triage

KIND = "session-sync"
PROJECT = "devkit"
# Where a peer keeps the name, from the home its login lands in.
PEER_FILE = f"AppData/Local/AgentTerminal/{carried.HOST_FILE}"

DOWN_AFTER = 24 * 3600.0
GAP = 3 * 3600.0
# At `job_claims.DISK_FLOOR_MB` a PC takes no more heavy work; twice that is while there is
# still room to act.
LOW_DISK_MB = 2 * job_claims.DISK_FLOOR_MB
# How often a PC with no name asks its peers for one: each that is off costs a timeout.
ASK_EVERY = 3600.0

Records = Mapping[str, fleet_ssh.Record]


@dataclass
class Watched:
    """What one pass did and found."""

    lines: list[str] = field(default_factory=list)
    findings: list[fix_findings.Finding] = field(default_factory=list)


# --- the name -----------------------------------------------------------------------------


def peer_host(record: fleet_ssh.Record, run: carried.Run | None = None) -> str:
    """The name in one peer's `sync-host.txt`; "" when it has none or did not answer."""
    with tempfile.TemporaryDirectory(prefix="devkit-carry-") as scratch:
        target = Path(scratch) / carried.HOST_FILE
        try:
            carried.sftp(
                record.host, f'-get {PEER_FILE} "{target.as_posix()}"\n', run, record.user
            )
            return target.read_text(encoding="utf-8-sig").strip()
        except (OSError, UnicodeDecodeError):
            return ""


def adopt(
    records: Records,
    here: str = "",
    data: Path | None = None,
    ask: Callable[[fleet_ssh.Record], str] = peer_host,
) -> str:
    """Write this PC's `sync-host.txt` from its peers' when it has none; what happened, ""
    when there was nothing to do."""
    folder = data or carried.data_dir()
    path = folder / carried.HOST_FILE
    if path.exists() or carried.sync_host(folder):
        return ""
    here = here or handoff.this_host()
    said = {host: ask(record) for host, record in sorted(records.items()) if host != here}
    named = {handoff.host_key(name): name for name in said.values() if name}
    fleet = {handoff.host_key(host) for host in (*records, here)}
    if not named:
        return "no peer names the PC that keeps sessions, so none are carried from this one"
    if len(named) > 1:
        return f"peers disagree on the PC that keeps sessions; {path} not written"
    [(key, name)] = named.items()
    if key not in fleet or not carried.HOST.fullmatch(name):
        return f"the PC peers keep sessions on is not one of the fleet; {path} not written"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8", newline="\n") as handle:
            handle.write(f"{name}\n")
    except OSError as exc:
        return f"could not write {path}: {exc}"
    return f"sessions are kept on {name}, as on this PC's peers: wrote {path}"


# --- the look -----------------------------------------------------------------------------


def offline_here(status_json: str) -> bool:
    """Whether Tailscale says this PC is itself off the tailnet. An unreadable status says
    nothing."""
    try:
        return (json.loads(status_json).get("Self") or {}).get("Online") is False
    except (ValueError, AttributeError):
        return False


def look(where: str, reading: carried.Reading, state: Mapping[str, Any], now: float) -> dict:
    """The state after one look: `down_since` counts from the first of an unbroken run of
    failures, and a failure keeps the sizes last read."""
    old = state if state.get("host") == where else {}
    new = {
        "host": where,
        "checked": now,
        "down_since": None,
        "problem": reading.problem,
        "free_mb": reading.free_mb,
        "store_bytes": reading.store_bytes,
    }
    if reading.problem:
        unbroken = old.get("down_since") and now - float(old.get("checked") or 0) <= GAP
        new["down_since"] = old["down_since"] if unbroken else now
        new["free_mb"], new["store_bytes"] = old.get("free_mb"), old.get("store_bytes")
    return new


def details(state: Mapping[str, Any], now: float, tailnet: str = "") -> list[str]:
    """What is wrong with the PC that keeps sessions, each stable across passes: no count,
    no time, and not which PC saw it, so every PC's row is one group."""
    host = state["host"]
    keeps = f"{host}, which keeps every PC's Claude sessions for agent-terminal,"
    if state["down_since"] is not None:
        if now - state["down_since"] < DOWN_AFTER:
            return []
        if tailnet_peers.is_off(tailnet, host):
            step = f"power on {host} and let it rejoin the tailnet"
            return [f"{keeps} has been off for a day -- {triage.PERSON_STEP} {step}"]
        return [
            f"{keeps} has not answered SFTP for a day: run `sftp {host}` to see why, and "
            "start its SSH server or repair the login; no session is carried until then"
        ]
    if state["free_mb"] is not None and state["free_mb"] < LOW_DISK_MB:
        return [
            f"{keeps} has under {LOW_DISK_MB // 1024} GB of disk left: free some there, but "
            f"delete nothing under ~/{carried.STORE}, which agent-terminal cleans up itself"
        ]
    return []


def report(state: Mapping[str, Any]) -> str:
    """One line on the PC that keeps sessions and the size of the store; "" when this PC
    has looked at none."""
    if not state.get("host"):
        return ""
    size, free = state.get("store_bytes"), state.get("free_mb")
    held = "size unknown" if size is None else f"{size / 1024**2:.1f} MB"
    room = "" if free is None else f", {free / 1024:.0f} GB free there"
    down = f"; NOT REACHED: {state['problem']}" if state.get("problem") else ""
    return f"sessions kept on {state['host']}: ~/{carried.STORE} is {held}{room}{down}"


def last_report(devkit_dir: Path) -> str:
    """`report` of the last look this PC took, asking nothing over the network."""
    return report(carried.read_state(devkit_dir))


def write_state(devkit_dir: Path, state: Mapping[str, Any]) -> None:
    path = devkit_dir / carried.STATE
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    part.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    part.replace(path)


def retire(devkit_dir: Path, keep: Sequence[str]) -> list[str]:
    """Resolve this PC's open rows but those in `keep`; lines for the record."""
    host = triage.harness_events.host_name()
    marker = f"{KIND}: "
    gone = [
        item
        for item in triage.open_items(triage.load(devkit_dir), (fix_findings.FINDING,))
        if (row := item.fields.get("detail", "")).startswith(marker)
        and item.host == host
        and row.removeprefix(marker) not in keep
    ]
    note = "no longer true, as of this look at the PC that keeps sessions"
    if gone:
        triage.resolve([item.id for item in gone], note, root=devkit_dir)
    return [f"retired [{item.id}] -- {note}" for item in gone]


def watch(
    devkit_dir: Path,
    now: float,
    data: Path | None = None,
    read: Callable[[str], carried.Reading] = carried.read_store,
    tailnet: Callable[[], str] = tailnet_peers.status,
) -> Watched:
    """One look at the PC that keeps sessions, written down, with what is wrong with it."""
    state = carried.read_state(devkit_dir)
    where = carried.sync_host(data)
    sessions, unread = carried.mine(data)
    wrong = [f"which copy of a carried worktree is newer cannot be told: {unread}"] if unread else []
    lines: list[str] = []
    if where:
        reading = read(where)
        status = tailnet() if reading.problem else ""
        if offline_here(status):
            return Watched(["this PC is off the tailnet: the PC that keeps sessions not judged"])
        after = look(where, reading, state, now)
        after["older"] = carried.older_now(sessions, reading, state)
        write_state(devkit_dir, after)
        lines.append(report(after))
        wrong += details(after, now, status)
    lines += retire(devkit_dir, wrong)
    return Watched(lines, [fix_findings.Finding(KIND, PROJECT, line) for line in wrong])


def join(git: fleet_ssh.Git) -> str:
    """`adopt` from the PCs the last fetch of devkit names (`fleet.py join`)."""
    published, _ = fleet_ssh.read_published(git, fetch=False)
    return adopt(fleet_ssh.records_of(published))


def scheduled(devkit_dir: Path, git: fleet_ssh.Git) -> Watched:
    """`adopt`, at most every `ASK_EVERY`, then `watch`, as `devkit-after-merge` runs them."""
    now = time.time()
    said = ""
    if not carried.sync_host():
        state = carried.read_state(devkit_dir)
        if now - float(state.get("asked_peers") or 0) >= ASK_EVERY:
            said = join(git)
            write_state(devkit_dir, {**state, "asked_peers": now})
    watched = watch(devkit_dir, now)
    return Watched([*([said] if said else []), *watched.lines], watched.findings)
