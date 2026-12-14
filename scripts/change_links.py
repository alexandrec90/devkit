#!/usr/bin/env python3
"""The change trail's records, and the links that hang each follow-up off its change.

`change_audit.py` hands every PR GitHub lists, and every default-branch commit with no
PR, to `upsert_pr` and `upsert_direct`; `link` then reads what the PRs themselves say to
put each in its chain (`change_log.py`). **A link is never guessed from timing alone**:

| A PR that | follows |
| --- | --- |
| says `Follows: #N` on a line of its own | #N, whatever else is true of it |
| is `Revert "<title> (#N)"` | #N |
| is `Reland: <title>` of a reverted PR | the PR that was reverted |
| came from robo QA's tree (`agent/qa-...`) | the first PR of the last batch QA failed before it was opened |

A fixer's PR (`agent/fix-...`) is linked by `change_verdicts.record_verdict` instead, once
a red it caused has turned green with it.

Tested in `tests/test_change_links.py`.
"""

from __future__ import annotations

import datetime as _dt
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import change_log
import robo_qa
import task_branch as tb

BODY_KEPT = 4000
FOLLOWS = re.compile(r"^\s*Follows:\s*#(\d+)", re.MULTILINE | re.IGNORECASE)
REVERT = re.compile(r'^Revert "(.*)"')
RELAND = re.compile(r"^Reland(?:ed)?\b[:\s-]*", re.IGNORECASE)
PR_NUMBER = re.compile(r"\(#(\d+)\)\s*$")
FIX_BRANCH = tb.BRANCH_PREFIX + "fix-"
QA_BRANCH = tb.BRANCH_PREFIX + "qa-"
STATES = {"MERGED": change_log.MERGED, "OPEN": change_log.OPEN}


def bare(title: str) -> str:
    """A title without its `(#N)` and any reland prefix, for matching one to another."""
    return RELAND.sub("", PR_NUMBER.sub("", title)).strip().lower()


def kind_of(pr: dict) -> str:
    """What sort of record `pr` is (`change_log`'s kinds)."""
    title, branch = str(pr.get("title", "")), str(pr.get("headRefName", ""))
    if robo_qa.bookkeeping(pr):
        return change_log.BOOKKEEPING
    if REVERT.match(title):
        return change_log.REVERT
    if RELAND.match(title):
        return change_log.RELAND
    if branch.startswith(QA_BRANCH):
        return change_log.QA_FIX
    if branch.startswith(FIX_BRANCH):
        return change_log.FIX
    return change_log.CHANGE


def upsert_pr(records: dict, pr: dict) -> dict:
    """The PR's record, its GitHub fields refreshed and its observations kept."""
    key = f"#{pr.get('number')}"
    record = records.setdefault(key, {"key": key, "stages": {}})
    merge = pr.get("mergeCommit") or {}
    record.update(
        {
            "number": pr.get("number"),
            "title": str(pr.get("title", "")),
            "body": str(pr.get("body") or "")[:BODY_KEPT],
            "url": str(pr.get("url", "")),
            "branch": str(pr.get("headRefName", "")),
            "author": str((pr.get("author") or {}).get("login", "")),
            "state": STATES.get(str(pr.get("state", "")).upper(), change_log.CLOSED),
            "created": str(pr.get("createdAt") or ""),
            "merged": str(pr.get("mergedAt") or ""),
            "closed": str(pr.get("closedAt") or ""),
            "sha": str(merge.get("oid", "")) if isinstance(merge, dict) else "",
            "kind": kind_of(pr),
        }
    )
    return record


def upsert_direct(records: dict, sha: str, when: str, subject: str) -> dict:
    """A default-branch commit that came with no PR: bookkeeping, or pushed directly."""
    key = f"commit:{sha[:12]}"
    record = records.setdefault(key, {"key": key, "stages": {}})
    kind = change_log.BOOKKEEPING if robo_qa.bookkeeping({"title": subject}) else change_log.DIRECT
    record.update(
        {
            "number": None,
            "title": subject,
            "body": "",
            "url": "",
            "branch": "",
            "state": change_log.MERGED,
            "created": when,
            "merged": when,
            "closed": when,
            "sha": sha,
            "kind": kind,
        }
    )
    return record


def set_link(record: dict, target: str, why: str, records: dict) -> None:
    """Hang `record` off `target` with `why`, unless it already hangs off something."""
    if target != record["key"] and target in records and not record.get("follows"):
        record["follows"], record["link_why"] = target, why


def local(stamp: str) -> str:
    """A GitHub UTC stamp as the naive local time robo QA writes, for ordering."""
    try:
        moment = _dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return stamp
    return moment.astimezone().replace(tzinfo=None).isoformat(timespec="seconds")


def qa_failure(record: dict, qa_history: list[dict]) -> dict:
    """The last QA round that failed before `record`, robo QA's fix, was opened."""
    opened = local(str(record.get("created", "")))
    failed = [
        entry
        for entry in qa_history
        if entry.get("result") == robo_qa.FAIL
        and entry.get("prs")
        and str(entry.get("at", "")) <= opened
    ]
    return failed[-1] if failed else {}


def link(records: dict, qa_history: list[dict]) -> None:
    """Hang each follow-up off the change it followed, from what the PRs say."""
    reverted: dict[str, str] = {}
    for record in sorted(records.values(), key=lambda r: str(r.get("created", ""))):
        title, kind = str(record.get("title", "")), record.get("kind")
        if match := FOLLOWS.search(str(record.get("body", ""))):
            record.pop("follows", None)
            set_link(record, f"#{match.group(1)}", "named on its Follows line", records)
        revert = REVERT.match(title) if kind == change_log.REVERT else None
        if revert and (inner := PR_NUMBER.search(revert.group(1))):
            target = f"#{inner.group(1)}"
            reverted[bare(revert.group(1))] = target
            set_link(record, target, f"reverts {target}", records)
        elif kind == change_log.RELAND and (target := reverted.get(bare(title), "")):
            set_link(record, target, f"relands {target} after its revert", records)
        elif kind == change_log.QA_FIX and (entry := qa_failure(record, qa_history)):
            why = f"robo QA failed: {entry.get('why', '')}"
            set_link(record, f"#{min(entry['prs'])}", why, records)
    mark_superseded(records)


def superseder(records: dict, closed: dict) -> str:
    """A merged PR that did what `closed` was for: its branch, its title, or naming it."""
    for other in records.values():
        if other is closed or other.get("state") != change_log.MERGED:
            continue
        if other.get("branch") and other.get("branch") == closed.get("branch"):
            return str(other["key"])
        if bare(str(other.get("title", ""))) == bare(str(closed.get("title", ""))):
            return str(other["key"])
        if other.get("follows") == closed["key"]:
            return str(other["key"])
    return ""


def mark_superseded(records: dict) -> None:
    """Each PR closed unmerged, with the merged PR that did its work, if any did."""
    for record in records.values():
        if (
            record.get("state") == change_log.CLOSED
            and record.get("kind") != change_log.BOOKKEEPING
        ):
            record["superseded_by"] = superseder(records, record)
