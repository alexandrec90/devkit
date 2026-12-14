#!/usr/bin/env python3
"""Stranded boxes on the harness ledger, so a session is sent at them.

`worktree.py reconcile` calls a box **stranded** once it has held work for a day with no
PR (`worktree.stranded`), and names `/triage-boxes` as the remedy. That heading reached
only its own log and the morning toast, and no job runs the skill: on desktop-b9fc8vp
`devkit--fix-pr750-1111`, `devkit--fix-pr760-1111` and `devkit--retire-carameli-rc-1111`
sat stranded from 2026-11-11 to the fleet audit of 2026-12-14, five and six commits each
never pushed, in a log that said so every fifteen minutes.

So the fix pass reads the last reconcile report (`worktree.RECONCILE_LOG`, under
devkit's checkout, where the scheduled job writes it) and files one finding per stranded
box, which the devkit session works with the rest of the ledger: ship it
(`worktree.py rescue <box> --ship`) or reap it, as `/triage-boxes` does. A row whose box
the newest report no longer calls stranded -- shipped, reaped, or given a PR -- is
retired. A report that cannot be read says nothing either way.

Tested in `tests/test_fix_stranded.py`.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fix_findings
import harness_triage as triage

KIND = "stranded-box"
# `worktree.RECONCILE_LOG`, spelled here: importing `worktree` for one constant would load
# six thousand lines into every pass (a test holds the two equal).
RECONCILE_LOG = Path("logs") / "reconcile.log"
# `worktree.render_reconcile`: the stranded heading, then a box per line under it.
HEADING = re.compile(r"^\s*stranded -- ")
BOX_LINE = re.compile(r"^ {4}(?P<box>\S+) -- ")
# `worktree.py`'s box names: `<project>--<task>`.
BOX_SEPARATOR = "--"


def stranded_boxes(text: str) -> list[str]:
    """The boxes the reconcile report `text` files under its stranded heading."""
    found: list[str] = []
    inside = False
    for line in text.splitlines():
        if HEADING.match(line):
            inside = True
        elif inside and (named := BOX_LINE.match(line)):
            found.append(named["box"])
        elif inside and not line.startswith(" " * 8):
            inside = False  # a blank line or the next heading; a note line stays inside
    return found


def project_of(box: str) -> str:
    """The project a box was cut for, off its name; the name itself when it has no
    separator."""
    return box.split(BOX_SEPARATOR, 1)[0]


def detail(box: str) -> str:
    """The finding's detail: stable across passes, so one box is one row."""
    return (
        f"{box} has held work over a day with no PR, and nobody is in it: read it, then "
        f"ship it (`python scripts/worktree.py rescue {box} --ship`) or reap it, as "
        "/triage-boxes does"
    )


def read_report(devkit_dir: Path) -> str | None:
    """The last reconcile report under `devkit_dir`; None when it cannot be read."""
    try:
        return (devkit_dir / RECONCILE_LOG).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def findings(devkit_dir: Path) -> list[fix_findings.Finding]:
    """A finding per box the last reconcile report calls stranded."""
    text = read_report(devkit_dir)
    boxes = stranded_boxes(text) if text is not None else []
    return [fix_findings.Finding(KIND, project_of(box), detail(box)) for box in boxes]


def retire_unstranded(devkit_dir: Path) -> list[str]:
    """Retire each open `KIND` row whose box the last report no longer calls stranded;
    lines for the record. Nothing is retired when the report cannot be read."""
    text = read_report(devkit_dir)
    if text is None:
        return []
    now = {f"{KIND}: {detail(box)}" for box in stranded_boxes(text)}
    marker = f"{KIND}: "
    gone = [
        item
        for item in triage.open_items(triage.load(devkit_dir), (fix_findings.FINDING,))
        if (said := item.fields.get("detail", "")).startswith(marker) and said not in now
    ]
    note = "the last reconcile no longer calls the box stranded: shipped, reaped or given a PR"
    if gone:
        triage.resolve([item.id for item in gone], note, root=devkit_dir)
    return [f"retired [{item.id}] -- {note}" for item in gone]
