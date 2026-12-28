"""Measure for checks/old-nvm-nodes-named.toml: is each unsupported Node here named?

The Nodes nvm installed are read off its own folder, and what is out of support off
endoflife.date. Then the PC is read and judged as `update_coverage.py --measure` does it,
and each unsupported major that no line names is counted.

Prints two `name = value` lines:

- `nvm_nodes`: how many Nodes nvm has here, so a folder that moved is not a clean reading;
- `old_nodes_unnamed`: the unsupported majors among them that the reading does not name.

Run with the machine's Python, stdlib only. Tested in `tests/test_check_old_nodes_named.py`.
"""

from __future__ import annotations

import datetime as _dt
import json
import re
import shutil
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import fleet
import fleet_versions
import pc_packages
import update_coverage

FEED = "https://endoflife.date/api/nodejs.json"


def majors(folders: Iterable[str]) -> list[str]:
    """The major of each Node in nvm's folder: `v20.20.2` as `20`."""
    found = (re.fullmatch(r"v(\d+)\.\d+\.\d+", name) for name in folders)
    return [one[1] for one in found if one]


def unsupported(rows: Iterable[Mapping[str, object]], today: str) -> set[str]:
    """The cycles whose support has ended, by a feed whose `eol` is a day or a yes or no."""
    return {
        str(row["cycle"])
        for row in rows
        if row["eol"] is True or (isinstance(row["eol"], str) and row["eol"] <= today)
    }


def unnamed(old: Iterable[str], lines: Iterable[str]) -> list[str]:
    """The majors in `old` that no line calls out of support."""
    said = [line for line in lines if "out of support" in line]
    return [
        major
        for major in sorted(set(old))
        if not any(re.search(rf"node\w*\.{major} is out", line, re.I) for line in said)
    ]


def main() -> int:
    nvm = shutil.which("nvm")
    installs = Path(nvm).parent / "installs" if nvm else None
    here = majors(p.name for p in installs.iterdir()) if installs and installs.is_dir() else []
    today = _dt.datetime.now(_dt.UTC).date()
    ended = unsupported(json.loads(update_coverage.fetch(FEED)), today.isoformat())
    pc = fleet_versions.read([], "here", [], fleet.spawn)
    wrong, held = pc_packages.Judge(today, {"node": sorted(ended)}).lines(pc.host, pc.packages)
    for line in [*wrong, *held]:
        print(f"  {line}")
    missed = unnamed(ended.intersection(here), [*wrong, *held])
    for major in missed:
        print(f"  Node {major} is installed, out of support, and not named")
    print(f"nvm_nodes = {len(here)}")
    print(f"old_nodes_unnamed = {len(missed)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
