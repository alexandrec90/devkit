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

**A session tree only an administrator can delete is the same shape** (`locked_trees`):
`session_trees.admin_only` names it in the reap's log with the command, and nobody read
that either. `groovy-napping-rabbit`, an empty pytest cache of 2026-09-23, was named every
fifteen minutes until the fleet audit of 2026-12-24. Every PC's SSH login is an
administrator's, so removing one is a fixer's step.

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

LOCKED_KIND = "locked-tree"
# `reap-stale.ARTIFACT`, and the line `session_trees.admin_only` puts in it.
REAP_LOG = Path("logs") / "reap-stale.log"
LOCKED_LINE = re.compile(
    r"^session tree (?P<tree>\S+): only an administrator can remove it .* run: (?P<command>.+)$"
)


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


def locked_trees(text: str) -> list[tuple[str, str]]:
    """`(<project>:<tree>, the elevated command)` for each session tree the reap report
    `text` says only an administrator can remove."""
    found = (LOCKED_LINE.match(line) for line in text.splitlines())
    return [(named["tree"], named["command"].strip()) for named in found if named]


def locked_detail(tree: str, command: str) -> str:
    """The finding's detail for a locked tree: its host leads, since only there is it."""
    host = fix_findings.harness_events.host_name()
    return (
        f"on {host} the session tree {tree} is one the unelevated reap may not delete: list "
        f"what it holds as an administrator (every PC's SSH login is one), and if that is "
        f"only a cache run `{command}`"
    )


def read_report(devkit_dir: Path, log: Path = RECONCILE_LOG) -> str | None:
    """The last report `log` under `devkit_dir`; None when it cannot be read."""
    try:
        return (devkit_dir / log).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def findings(devkit_dir: Path) -> list[fix_findings.Finding]:
    """A finding per box the last reconcile report calls stranded, and per session tree
    the last reap report calls locked."""
    boxes = stranded_boxes(read_report(devkit_dir) or "")
    trees = locked_trees(read_report(devkit_dir, REAP_LOG) or "")
    return [fix_findings.Finding(KIND, project_of(box), detail(box)) for box in boxes] + [
        fix_findings.Finding(LOCKED_KIND, tree.partition(":")[0], locked_detail(tree, command))
        for tree, command in trees
    ]


def _retire(devkit_dir: Path, kind: str, now: set[str], note: str) -> list[str]:
    """Resolve each open `kind` row whose detail is not in `now`; lines for the record."""
    gone = [
        item
        for item in triage.open_items(triage.load(devkit_dir), (fix_findings.FINDING,))
        if (said := item.fields.get("detail", "")).startswith(f"{kind}: ")
        and said.removeprefix(f"{kind}: ") not in now
    ]
    if gone:
        triage.resolve([item.id for item in gone], note, root=devkit_dir)
    return [f"retired [{item.id}] -- {note}" for item in gone]


def retire_unstranded(devkit_dir: Path) -> list[str]:
    """Retire each open row whose box or tree the last report no longer names; lines for
    the record. A report that cannot be read retires nothing of its kind."""
    lines: list[str] = []
    if (text := read_report(devkit_dir)) is not None:
        note = "the last reconcile no longer calls the box stranded: shipped, reaped or given a PR"
        lines += _retire(devkit_dir, KIND, {detail(box) for box in stranded_boxes(text)}, note)
    if (text := read_report(devkit_dir, REAP_LOG)) is not None:
        note = "the last reap no longer finds the tree locked: it is gone"
        now = {locked_detail(tree, command) for tree, command in locked_trees(text)}
        lines += _retire(devkit_dir, LOCKED_KIND, now, note)
    return lines
