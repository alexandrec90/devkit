#!/usr/bin/env python3
"""Every PC's trail of changes as one: what each PC sends, and how they are joined.

`change_audit.py` runs on every PC and records only the results that PC holds, and each
project's end-to-end tests, deploy and robo QA run on one PC (`devkit.localE2e`). A page
showing one PC's trail showed the rest as "no result": on 2026-12-25 Deployed and QA were
grey for nearly every change, and a project checked out only elsewhere was not listed.

So a PC answers `devkit_dashboard.py --machine` with its trail (`packed`), and the page's
PC joins them (`joined`). **A green beats a red**: a green at a commit is true of every
change it contains, whichever PC ran it, so another PC's red there is history. Bodies are
cut to what the page shows and the whole is compressed, since it crosses ssh every round.

Tested in `tests/test_change_fleet.py`.
"""

from __future__ import annotations

import base64
import copy
import datetime as _dt
import json
import sys
import zlib
from collections.abc import Iterable, Mapping
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import change_log
from change_log import FAILED, NA, PASSED, REPORTED

RANK = {NA: 0, FAILED: 1, PASSED: 2, REPORTED: 3}
EPOCH = _dt.datetime(1970, 1, 1, tzinfo=_dt.UTC)


def packed(root: Path = change_log.REPO_ROOT) -> str:
    """This PC's whole trail as one compressed string, for the PC that serves the page."""
    logs = [change_log.load(name, root) for name in change_log.projects(root)]
    for log in logs:
        for record in log["records"].values():
            # One past what is shown, so the page still marks a longer one as cut.
            record["body"] = str(record.get("body") or "")[: change_log.BODY_SHOWN + 1]
    return base64.b64encode(zlib.compress(json.dumps(logs).encode("utf-8"))).decode("ascii")


def unpacked(text: object) -> list[dict] | None:
    """The logs in another PC's `packed` answer; None when it sent none that reads."""
    if not isinstance(text, str):
        return None
    try:
        logs = json.loads(zlib.decompress(base64.b64decode(text)))
    except (ValueError, zlib.error):
        return None
    if not isinstance(logs, list):
        return None
    return [
        {**change_log.empty(str(log["project"])), **log}
        for log in logs
        if isinstance(log, dict) and log.get("project") and isinstance(log.get("records"), dict)
    ]


def _at(seen: Mapping) -> _dt.datetime:
    return change_log.parse_time(seen.get("at")) or EPOCH


def better(ours: dict, theirs: dict) -> dict:
    """Which of two PCs' verdicts on one stage of one change stands."""
    pair = {ours.get("status"), theirs.get("status")}
    if pair == {PASSED, REPORTED}:
        return max(ours, theirs, key=_at)
    won, lost = ours, theirs
    if RANK.get(str(theirs.get("status")), 0) > RANK.get(str(ours.get("status")), 0):
        won, lost = theirs, ours
    if pair == {PASSED, FAILED} and _at(lost) < _at(won) and not won.get("history"):
        past = {key: lost[key] for key in ("status", "sha", "at", "detail") if key in lost}
        return {**won, "history": [past]}
    return won


def _note_rank(note: str) -> int:
    """How much a PC's note on where a change stands with QA says: the PC running its QA
    knows more than one that only waits, or that began after it."""
    if note.startswith("before"):
        return 1
    return 2 if note.startswith("waits") else 3


def _join(ours: dict, theirs: dict) -> None:
    """Add to `ours` what `theirs`, the same change on another PC, knows beyond it."""
    stages = ours.setdefault("stages", {})
    for stage, seen in (theirs.get("stages") or {}).items():
        stages[stage] = better(stages[stage], seen) if stages.get(stage) else seen
    acks = [one["acked"] for one in (ours, theirs) if one.get("acked")]
    if acks:
        ours["acked"] = max(acks, key=_at)
    notes = [str(one["qa_note"]) for one in (ours, theirs) if one.get("qa_note")]
    if notes:
        ours["qa_note"] = max(notes, key=_note_rank)
    for name, value in theirs.items():
        if not ours.get(name):
            ours[name] = value


def joined(logs: Iterable[dict]) -> list[dict]:
    """One log per project from every PC's, the one read last deciding what they disagree
    on outside the verdicts: a PR it saw merged is not still open."""
    found: dict[str, dict] = {}
    for log in sorted(logs, key=lambda one: str(one.get("fetched") or ""), reverse=True):
        whole = found.get(log["project"])
        if whole is None:
            found[log["project"]] = copy.deepcopy(log)
            continue
        for stage, has in (log.get("tiers") or {}).items():
            whole["tiers"][stage] = bool(has or whole["tiers"].get(stage))
        for key, record in log["records"].items():
            if key in whole["records"]:
                _join(whole["records"][key], record)
            else:
                whole["records"][key] = copy.deepcopy(record)
    return [found[name] for name in sorted(found)]


def view(root: Path, now: _dt.datetime, trails: Mapping[str, object]) -> dict:
    """The Changes tab: this PC's trail joined with each other PC's `packed` one, by host.
    `missing` names the PCs whose trail could not be read, so a gap has its reason."""
    logs = [change_log.load(name, root) for name in change_log.projects(root)]
    missing = []
    for host, text in sorted(trails.items()):
        theirs = unpacked(text)
        if theirs is None:
            missing.append(host)
        else:
            logs += theirs
    return {**change_log.view_of(joined(logs), now), "missing": missing}
