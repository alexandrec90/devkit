"""Measure for checks/old-node-retired-b9fc8vp.toml: has the queued agent taken the unsupported
Node off a PC, and left it one that works?

    old_node_retired.py HOST

Asks HOST over SSH what `nvm list` holds and which Node its shell runs, and endoflife.date
what is out of support. Changes nothing there. Prints two `name = value` lines:

- `old_node_retired`: 1 once nvm has no Node there that is out of support, one held in
  `scripts/fleet-holds.toml` for an app that needs it aside;
- `default_node_supported`: 1 while the Node HOST's shell runs is still supported.

An ssh that fails exits with its own code and words, which `acceptance.py` reads to tell a PC
that is off from one that refuses. An answer that names no Node exits 1: it is no reading.

Run with the machine's Python, stdlib only. Tested in `tests/test_check_old_node_retired.py`.
"""

from __future__ import annotations

import datetime as _dt
import json
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from old_nodes_named import FEED, majors, pc_packages, unsupported, update_coverage

NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)
SSH = ("ssh", "-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20")


def left(
    host: str,
    listing: str,
    ended: set[str],
    holds: Iterable[pc_packages.Hold],
    today: _dt.date,
) -> list[str]:
    """The Nodes of an `nvm list` that are out of support and that no good hold covers."""
    kept = list(holds)
    return [
        one
        for one in pc_packages.nodes(listing)
        if pc_packages.family(one)[1] in ended and pc_packages.held(host, one, kept, today) is None
    ]


def ask(host: str, *command: str) -> str:
    """What `command` prints on `host`; ends the run with ssh's own code where it fails."""
    done = subprocess.run(
        [*SSH, host, *command],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        creationflags=NO_WINDOW,
        check=False,
    )
    if done.returncode:
        print(done.stderr.strip() or done.stdout.strip(), file=sys.stderr)
        sys.exit(done.returncode)
    return done.stdout


def main(argv: list[str]) -> int:
    host = argv[0]
    today = _dt.datetime.now(_dt.UTC).date()
    listing = ask(host, "nvm", "list")
    default = majors([ask(host, "node", "--version").strip()])
    if not pc_packages.nodes(listing) or not default:
        print(f"{host} named no Node: {listing.strip()!r}", file=sys.stderr)
        return 1
    ended = unsupported(json.loads(update_coverage.fetch(FEED)), today.isoformat())
    old = left(host, listing, ended, pc_packages.load_holds(), today)
    for one in old:
        print(f"  {host}: {one} is out of support and still installed")
    print(f"old_node_retired = {int(not old)}")
    print(f"default_node_supported = {int(default[0] not in ended)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
