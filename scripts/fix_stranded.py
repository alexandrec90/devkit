#!/usr/bin/env python3
"""Stranded boxes, trees and checkouts on the harness ledger, so a session is sent at them.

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
administrator's, so removing one is a fixer's step. Its row closes when the directory is
gone from disk (`still_there`), never on the report's silence: a removal that fails
partway leaves a husk with a fresh mtime, which the reap passes over unsaid for
`session_trees.QUIET_HOURS`. On 2026-12-25 that silence retired three rows four minutes
after they were filed, and the reap named the same trees again twelve hours later.

**So is a session tree whose commits no PR holds** (`stranded_trees`), the box tier's
stranded state in the other tier: `session_trees` names it, and whether its work is still
wanted is a session's to judge. Its row stays open while the report leaves the tree
unjudged (`unjudged`), or an hour of GitHub answering nothing would retire and refile it.

**And one holding files nobody committed** (`UNSAVED_KIND`), which the reap used to keep
without naming: eight stood on desktop-b9fc8vp at the fleet audit of 2026-12-27, for up to
three months.

**And so is a static checkout parked on unshipped work** (`stranded_checkouts`), which the
same reconcile report marks (`worktree.mark_stranded_checkouts`) and only printed until the
fleet audit of 2026-12-26: two checkouts held the only copy of their commits for days, and
fell behind origin while they did, since the sync steps over a checkout holding work.

**A report older than a resolution files nothing against it** (`unanswered`). The reports
are up to fifteen minutes old: on 2026-12-25 a fixer removed two stranded trees and
resolved their rows, and five minutes later the pass filed both again off the old log.

Tested in `tests/test_fix_stranded.py`.
"""

from __future__ import annotations

import datetime as _dt
import re
import sys
from collections.abc import Callable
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

CHECKOUT_KIND = "stranded-checkout"
# `worktree.render_checkout_sync`: the count it opens with, then a checkout per line.
CHECKOUTS_READ = re.compile(r"^  checkouts: ", re.MULTILINE)
CHECKOUT_LINE = re.compile(
    r"^ {4}(?P<project>\S+) \[[\w-]+\] -- .* -- stranded on (?P<branch>\S+), quiet \d+d$"
)

LOCKED_KIND = "locked-tree"
# `reap-stale.ARTIFACT`, and the line `session_trees.admin_only` puts in it.
REAP_LOG = Path("logs") / "reap-stale.log"
LOCKED_LINE = re.compile(
    r"^session tree (?P<tree>\S+): only an administrator can remove it .* run: (?P<command>.+)$"
)
# The tree in that command, in either of `admin_only`'s spellings. Greedy: a path may hold
# an apostrophe.
LOCKED_PATH = re.compile(r"(?:-LiteralPath|sudo rm -rf) '(?P<path>.+)'")

TREE_KIND = "stranded-tree"
# `session_trees.STRANDED_SAID`, then the tree's path.
STRANDED_LINE = re.compile(
    r"^session tree (?P<tree>\S+): no PR holds its commits, and it has been quiet .* -- kept: "
    r"(?P<path>.+)$"
)
UNSAVED_KIND = "unsaved-tree"
# `session_trees.UNSAVED_SAID`, then the tree's path.
UNSAVED_LINE = re.compile(
    r"^session tree (?P<tree>\S+): it holds work saved nowhere else, untouched .* -- kept: "
    r"(?P<path>.+)$"
)
# What the reap says of a tree it could not settle, of a checkout whose PRs it could not
# read, and of a pass that never reached the trees.
UNJUDGED_TREE = re.compile(r"^session tree (?P<tree>\S+): .* -- kept$")
UNJUDGED_CHECKOUT = re.compile(r"^session trees in (?P<project>\S+): ")
NOT_ASSESSED = "-- nothing assessed"
# How long before it writes its report a job may have looked at a tree. Both jobs take
# about a minute, and run every fifteen.
GATHERING = _dt.timedelta(minutes=10)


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


def stranded_checkouts(text: str) -> list[tuple[str, str]]:
    """`(project, branch)` for each static checkout the reconcile report `text` says holds
    work nobody has touched for over a day."""
    found = (CHECKOUT_LINE.match(line) for line in text.splitlines())
    return [(named["project"], named["branch"]) for named in found if named]


def checkout_detail(project: str, branch: str) -> str:
    """The finding's detail for a stranded checkout: its host leads, since only there is it."""
    return (
        f"on {fix_findings.harness_events.host_name()} the {project} checkout has sat on "
        f"{branch} for over a day with work no open PR holds: read it, then land what is still "
        f"wanted from a fresh worktree cut off {branch} (uncommitted files copied over), and "
        "once merged put the checkout back on its default branch, or nothing syncs it"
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


def still_there(said: str) -> bool:
    """Whether the locked tree whose detail is `said` is on disk yet, whatever the reap's
    last report leaves out. Only this machine's rows are asked (`triage.load`)."""
    named = LOCKED_PATH.search(said)
    return named is not None and Path(named["path"]).exists()


def stranded_trees(text: str, said: re.Pattern[str] = STRANDED_LINE) -> list[tuple[str, str]]:
    """`(<project>:<tree>, its path)` for each session tree the reap report `text` says
    holds commits no PR does, or with `UNSAVED_LINE` work nobody committed."""
    found = (said.match(line) for line in text.splitlines())
    return [(named["tree"], named["path"].strip()) for named in found if named]


def _tree_lead(tree: str) -> str:
    """How a stranded tree's detail opens, which is what `unjudged` knows its row by."""
    return f"on {fix_findings.harness_events.host_name()} the session tree {tree} "


def tree_detail(tree: str, path: str) -> str:
    """The finding's detail for a stranded tree: its host leads, since only there is it."""
    return (
        f"{_tree_lead(tree)}holds commits no PR does, and nobody is in it: compare them with "
        f"origin's default branch, land from a fresh tree what is missing there and still "
        f"wanted, then `git worktree remove {path}` from its checkout; push its branch first "
        "if origin lacks it"
    )


def unsaved_detail(tree: str, path: str) -> str:
    """The finding's detail for a tree of uncommitted work. A person may have written it,
    so all of it is pushed before the tree goes, whatever the session makes of it."""
    return (
        f"{_tree_lead(tree)}holds uncommitted work, untouched for days with nobody in it: "
        f"commit all of it there and push its branch, so none is lost, then compare it with "
        f"origin's default branch, land from a fresh tree what is missing there and still "
        f"wanted, and `git worktree remove {path}` from its checkout"
    )


def unjudged(text: str, said: str) -> bool:
    """Whether the reap report `text` reached no verdict on the tree whose detail is
    `said`, so its silence does not mean the tree was settled."""
    if NOT_ASSESSED in text:
        return True
    leads = []
    for line in text.splitlines():
        if named := UNJUDGED_TREE.match(line):
            leads.append(_tree_lead(named["tree"]))
        elif named := UNJUDGED_CHECKOUT.match(line):
            leads.append(_tree_lead(f"{named['project']}:").rstrip())
    return said.startswith(tuple(leads))


def read_report(devkit_dir: Path, log: Path = RECONCILE_LOG) -> str | None:
    """The last report `log` under `devkit_dir`; None when it cannot be read."""
    try:
        return (devkit_dir / log).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def unanswered(
    devkit_dir: Path, log: Path, found: list[fix_findings.Finding]
) -> list[fix_findings.Finding]:
    """`found`, read off `log`, without what was resolved after the job looked: that
    report says nothing against the fix, and the job's next one will."""
    if not found:
        return []
    try:
        written = _dt.datetime.fromtimestamp((devkit_dir / log).stat().st_mtime, _dt.UTC)
    except OSError:
        return found
    looked = (written - GATHERING).isoformat(timespec="seconds")
    fixes = triage.past_fixes(triage.load(devkit_dir))
    return [
        finding
        for finding in found
        if not any(
            fix_findings.after(looked, triage.resolved_at(fix))
            for fix in fixes.get(fix_findings.signature(finding), [])
        )
    ]


def findings(devkit_dir: Path) -> list[fix_findings.Finding]:
    """A finding per box and static checkout the last reconcile report calls stranded, and
    per session tree the last reap report calls locked or stranded, bar one resolved since
    (`unanswered`)."""
    reconciled = read_report(devkit_dir) or ""
    held = [
        fix_findings.Finding(KIND, project_of(box), detail(box))
        for box in stranded_boxes(reconciled)
    ] + [
        fix_findings.Finding(CHECKOUT_KIND, project, checkout_detail(project, branch))
        for project, branch in stranded_checkouts(reconciled)
    ]
    reaped = read_report(devkit_dir, REAP_LOG) or ""
    trees = [
        (LOCKED_KIND, tree, locked_detail(tree, command)) for tree, command in locked_trees(reaped)
    ] + [(TREE_KIND, tree, tree_detail(tree, path)) for tree, path in stranded_trees(reaped)]
    trees += [
        (UNSAVED_KIND, tree, unsaved_detail(tree, path))
        for tree, path in stranded_trees(reaped, UNSAVED_LINE)
    ]
    return unanswered(devkit_dir, RECONCILE_LOG, held) + unanswered(
        devkit_dir,
        REAP_LOG,
        [fix_findings.Finding(kind, tree.partition(":")[0], said) for kind, tree, said in trees],
    )


def _retire(
    devkit_dir: Path,
    kind: str,
    now: set[str],
    note: str,
    held: Callable[[str], bool] = lambda _said: False,
) -> list[str]:
    """Resolve each open `kind` row whose detail is not in `now` and not `held`; lines for
    the record."""
    gone = [
        item
        for item in triage.open_items(triage.load(devkit_dir), (fix_findings.FINDING,))
        if (row := item.fields.get("detail", "")).startswith(f"{kind}: ")
        and (said := row.removeprefix(f"{kind}: ")) not in now
        and not held(said)
    ]
    if gone:
        triage.resolve([item.id for item in gone], note, root=devkit_dir)
    return [f"retired [{item.id}] -- {note}" for item in gone]


def retire_unstranded(devkit_dir: Path) -> list[str]:
    """Retire each open row whose box, checkout or tree the last report no longer names;
    lines for the record. A report that cannot be read retires nothing of its kind, nor one
    whose checkout half ran out of time (`worktree.sync_in_time`) a checkout's."""
    lines: list[str] = []
    if (text := read_report(devkit_dir)) is not None:
        note = "the last reconcile no longer calls the box stranded: shipped, reaped or given a PR"
        lines += _retire(devkit_dir, KIND, {detail(box) for box in stranded_boxes(text)}, note)
        if CHECKOUTS_READ.search(text):
            note = "the last reconcile no longer calls the checkout stranded: landed or in use"
            now = {checkout_detail(project, on) for project, on in stranded_checkouts(text)}
            lines += _retire(devkit_dir, CHECKOUT_KIND, now, note)
    if (text := read_report(devkit_dir, REAP_LOG)) is not None:
        note = "the last reap no longer finds the tree locked: it is gone"
        now = {locked_detail(tree, command) for tree, command in locked_trees(text)}
        lines += _retire(devkit_dir, LOCKED_KIND, now, note, still_there)
        note = "the last reap no longer calls the tree stranded: landed, reaped or in use"
        now = {tree_detail(tree, path) for tree, path in stranded_trees(text)}
        lines += _retire(devkit_dir, TREE_KIND, now, note, lambda said: unjudged(text, said))
        note = "the last reap no longer calls the tree's work unsaved: committed, gone or in use"
        now = {unsaved_detail(tree, path) for tree, path in stranded_trees(text, UNSAVED_LINE)}
        lines += _retire(devkit_dir, UNSAVED_KIND, now, note, lambda said: unjudged(text, said))
    return lines
