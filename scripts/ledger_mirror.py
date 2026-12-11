#!/usr/bin/env python3
"""Each online peer's own harness-ledger shard, copied to this PC over SSH.

    ledger_mirror.py shard    # this PC's own shard, as JSON: what a peer reads over SSH
    ledger_mirror.py pull     # every online peer's, into logs/peers/ (the after-merge pass)

Each machine files to its own shard, and without a shared folder (`ledger-pool.py`) no
other PC read it. A PC with `devkit.fixPass` off, or whose Claude Code login is refused,
works nothing on its own ledger, so its rows waited for a fixer no PC would ever send,
and its person's steps reached nobody: on 2026-12-11 alex-pc held 7a4bf8a5 and
desktop-b9fc8vp 76 rows, one of them "run `claude auth login` on this machine" on a PC
nobody sits at.

So every PC's after-merge pass copies each online peer's shard into `logs/peers/`
(`harness_triage.PEERS_DIR`), with whether that peer drains its own ledger. The reading
half is `harness_triage.peer_items`: every peer's verdicts count everywhere, so a group
one PC retires is retired on all; and the rows of a peer that drains nothing are this
PC's to send at and to show the person. Nothing is ever written to a peer, and this PC's
own shard is never overwritten, so the rule that no machine writes another's file holds.

A pooled ledger already carries every shard, so a pooled PC mirrors nothing. A peer that
does not answer, or whose checkout predates this script, keeps its last copy.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collector_handoff as handoff
import fix_loop
import fleet
import harness_triage as triage
import machine_role

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = "ledger_mirror.py"
# A peer's whole shard comes back in one answer; a long-lived one is a few megabytes.
TIMEOUT = 90
# What a peer's shard may be called here: `harness_events.ledger_name`, and nothing that
# could leave `logs/peers/` or land on this PC's own name.
SHARD_NAME = re.compile(r"harness-events-[a-z0-9][a-z0-9-]*\.log")

Runner = Callable[[Sequence[str], int], tuple[int, str]]


def drains(root: Path, host: str) -> bool:
    """Whether this PC's own fix pass works its ledger: it dispatches, and its Claude Code
    login is not refused (`fix_loop.login_refused`), which kills every session it sends."""
    if not machine_role.dispatches_beside(root):
        return False
    return not fix_loop.login_refused(triage.load(root), host)


def shard(root: Path = REPO_ROOT) -> dict[str, Any]:
    """This PC's own shard and whether it drains it, as a peer's `pull` reads them."""
    host = triage.harness_events.host_name()
    path = triage.harness_events.ledger_path(root)
    try:
        text = path.read_text(encoding="utf-8") if path is not None else ""
    except (OSError, UnicodeDecodeError):
        text = ""
    return {
        "name": triage.harness_events.ledger_name(),
        "text": text,
        "drains": drains(root, host),
    }


def accepted(answer: Any, own: str) -> tuple[str, str, bool] | str:
    """`(name, text, drains)` from a peer's answer, or why it was refused."""
    if not isinstance(answer, dict):
        return "answered something other than a shard"
    name, text, says = answer.get("name"), answer.get("text"), answer.get("drains")
    if not isinstance(name, str) or not SHARD_NAME.fullmatch(name):
        return f"named its shard {name!r}"
    if name == own:
        return "named this PC's own shard"
    if not isinstance(text, str) or not isinstance(says, bool):
        return "answered a shard without its text or whether it drains"
    return name, text, says


def keep(where: Path, name: str, text: str, says: bool) -> None:
    """Write one peer's shard whole, and whether it drains, each replaced at once so a
    reader never sees half of either."""
    where.mkdir(parents=True, exist_ok=True)
    part = where / f".{name}.part"
    part.write_text(text, encoding="utf-8", newline="")
    os.replace(part, where / name)
    flags = where / triage.DRAINS
    try:
        said = json.loads(flags.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        said = {}
    said = said if isinstance(said, dict) else {}
    said[name] = says
    part = where / f".{triage.DRAINS}.part"
    part.write_text(json.dumps(said, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(part, flags)


def answer_of(out: str) -> Any:
    """The JSON line a peer's `shard` printed last; None when there is none."""
    lines = out.strip().splitlines()
    try:
        return json.loads(lines[-1]) if lines else None
    except ValueError:
        return None


def pull(
    root: Path,
    run: Runner = fleet.spawn,
    hosts: Sequence[str] | None = None,
    facts: Any = None,
) -> list[str]:
    """Copy each online peer's shard into `logs/peers/`; one line per peer for the log."""
    events = triage.harness_events
    base = events.ledger_root(root)
    where = triage.peers_dir(root)
    if base is None or where is None or events.pool_named(base) is not None:
        return []  # no ledger here, or a pool that carries every shard already
    here = handoff.this_host()
    peers = [host for host in (online(run) if hosts is None else hosts) if host != here]
    if peers and facts is None:
        facts = fleet.known_here(root)
    argv = {host: fleet.remote_for(host, root, SCRIPT, "shard", facts=facts) for host in peers}
    return [copy_one(host, run(argv[host], TIMEOUT), where) for host in peers]


def online(run: Runner) -> list[str]:
    """The workstations Tailscale shows online (`fleet.tailnet_hosts`); none unread."""
    code, out = run(["tailscale", "status", "--json"], fleet.TAILSCALE_TIMEOUT)
    try:
        return fleet.tailnet_hosts(out)[0] if code == 0 else []
    except (ValueError, AttributeError):
        return []


def copy_one(host: str, said: tuple[int, str], where: Path) -> str:
    """Keep what `host` answered to `shard` under `where`; the line saying what happened."""
    code, out = said
    if code != 0:
        why = "its checkout predates it" if "can't open file" in out else f"exit {code}"
        return f"ledger-mirror: {host} not read ({why}), its last copy kept"
    got = accepted(answer_of(out), triage.harness_events.ledger_name())
    if isinstance(got, str):
        return f"ledger-mirror: {host} refused: it {got}"
    name, text, says = got
    try:
        keep(where, name, text, says)
    except OSError as exc:
        return f"ledger-mirror: {host} not kept: {exc}"
    state = "drains its own" if says else "drains nothing: its rows are this PC's"
    return f"ledger-mirror: {host} copied, {state}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("verb", choices=("shard", "pull"))
    args = parser.parse_args(argv)
    if args.verb == "shard":
        print(json.dumps(shard()))
        return 0
    for line in pull(REPO_ROOT):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
