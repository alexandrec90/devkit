#!/usr/bin/env python3
"""Acceptance checks nobody is working on, on the harness ledger, so a session is sent.

`acceptance.py` sends a project's fixer at a check that failed, and at the second fail
calls it `reported` and sends no more: its fixer could not move it. On a PC that sends no
fixers (`devkit.fixPass`) the first fail is reported, since its red would reach nobody, and
`after-merge-pass.py` files it there. It once stood until the owner ran `reopen`, which
nothing told them was theirs. At the fleet audit of 2026-12-27 fifteen stood so on two PCs,
the oldest since 2026-12-14. Seven had been failed for not measuring the request, which is a
rewrite any session can make, and three last failed because `gh` had not answered, its rate
limit spent.

So the fix pass files one `check-reported` finding for each, which the devkit session
works with the rest of the ledger, and retires it once the check is no longer reported
or its file has changed (`stuck`): `acceptance.tend` judges an edited one anew.

**A look older than a resolution files nothing against it** (`findings`), as in
`fix_stranded.unanswered`: the fix has yet to merge, or to be measured. `acceptance.py`
looks again once a day and stamps it, so a fix that did not hold is filed again then.

Tested in `tests/test_fix_checks.py`.
"""

from __future__ import annotations

import datetime as _dt
import re
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import acceptance
import fix_findings
import harness_triage as triage

KIND = "check-reported"
RETIRED = "the check is no longer reported: edited, passing or gone"
# The check a finding is about, out of its `Stuck.detail`.
NAMED = re.compile(
    r"\bthe acceptance check (?P<project>[^\s/]+)/checks/(?P<ident>[a-z0-9-]+)\.toml "
)


def claim_of(project: str, ident: str) -> str:
    """The claim across PCs of the work on one check, whoever does it: the fixer sent at
    its finding (`fix_backlog.group_claims`) and the robo QA of a change to it
    (`robo_qa.take_checks`), which fixed one verdict twice on 2026-12-28 (63dde3f6). It
    opens as `fix_backlog.GROUP_CLAIM` does, so a pass reads it with the peers' others."""
    return f"ledger-check-{project}-{ident}"


def claim_named(detail: str) -> str:
    """`claim_of` the check a ledger row's `detail` is about, "" for any other row."""
    named = NAMED.search(detail) if detail.startswith(f"{KIND}: ") else None
    return claim_of(named["project"], named["ident"]) if named else ""


@dataclass(frozen=True)
class Stuck:
    """A reported check: whose, why it failed, and when it was last looked at (UTC)."""

    project: str
    ident: str
    why: str
    looked: str

    def detail(self) -> str:
        """The finding's detail: stable while the check fails for one reason, and opening
        with the host, since its record is only there."""
        host = fix_findings.harness_events.host_name()
        name = f"{self.project}/checks/{self.ident}.toml"
        return (
            f"on {host} the acceptance check {name} failed and its project gets no more "
            f"fixers for it -- {self.why}: read why and measured in devkit's "
            f"logs/acceptance/{self.project}/{self.ident}/state.json there, then fix the check "
            "where it is at fault (never looser), else the system; a merged edit to the check "
            "has it judged again, and so do numbers that pass"
        )


def _utc(stamp: str) -> str:
    """`acceptance.now_stamp`'s local time as the ledger's UTC; "" when unreadable."""
    try:
        return _dt.datetime.fromisoformat(stamp).astimezone(_dt.UTC).isoformat(timespec="seconds")
    except ValueError:
        return ""


def stuck(devkit_dir: Path, root: Path) -> list[Stuck]:
    """Each check `acceptance.py` calls reported on this machine whose file, in the
    project's checkout under `root`, is the one that failed and still runs here. A check
    since edited is to be judged anew, and one deleted or moved to another PC is over."""
    host = acceptance.socket.gethostname()
    found = []
    for path in sorted((devkit_dir / acceptance.STATE_DIR).glob(f"*/*/{acceptance.STATE_FILE}")):
        project, ident = path.parent.parent.name, path.parent.name
        state = acceptance.load_state(project, ident, devkit_dir)
        if state.status != acceptance.REPORTED:
            continue
        try:
            _, check = acceptance.check_in_tree(root / project, ident)
        except SystemExit:
            continue
        if check.digest == state.digest and acceptance.runs_here(check, host):
            looked = _utc(state.retried or state.concluded)
            found.append(Stuck(project, ident, state.why, looked))
    return found


def findings(devkit_dir: Path, root: Path) -> list[fix_findings.Finding]:
    """A finding per `stuck` check, bar one resolved since it was last looked at."""
    if not (found := stuck(devkit_dir, root)):
        return []
    fixes = triage.past_fixes(triage.load(devkit_dir))
    kept = []
    for one in found:
        finding = fix_findings.Finding(KIND, one.project, one.detail())
        past = fixes.get(fix_findings.signature(finding), [])
        if not any(fix_findings.after(one.looked, triage.resolved_at(fix)) for fix in past):
            kept.append(finding)
    return kept


def retire(devkit_dir: Path, root: Path) -> list[str]:
    """Resolve each open row of this kind this machine filed whose check is no longer
    `stuck`; lines for the record."""
    now = {f"{KIND}: {one.detail()}" for one in stuck(devkit_dir, root)}
    ours = f"{KIND}: on {fix_findings.harness_events.host_name()} "
    gone = [
        item
        for item in triage.open_items(triage.load(devkit_dir), (fix_findings.FINDING,))
        if (said := item.fields.get("detail", "")).startswith(ours) and said not in now
    ]
    if gone:
        triage.resolve([item.id for item in gone], RETIRED, root=devkit_dir)
    return [f"retired [{item.id}] -- {RETIRED}" for item in gone]
