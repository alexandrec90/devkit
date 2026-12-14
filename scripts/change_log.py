#!/usr/bin/env python3
"""The audit trail of every change: its file, its chains, and the dashboard's view.

`change_audit.py` writes `logs/changes/<project>.json` on every `devkit-local-e2e` fire;
devkit's dashboard reads it through `view`. This module is the shape of that file and
nothing else, so the dashboard, which a console interpreter serves, imports it without
pulling in `gh` or git.

**A change is a chain of PRs.** Its root is the PR that made it; every PR that followed
it -- the fixer's for a red it caused, robo QA's fix, a revert, a reland, a PR naming it
on a `Follows: #N` line -- hangs off the root (`Record.follows`), with what went wrong
(`link_why`). Each record carries every stage's verdict as it was observed (`stages`):
CI, the three local tiers, the deploy, robo QA. **A verdict is never overwritten, only
followed**: a red that later went green keeps the red in its `history`, with the PR that
fixed it (`fixed_by`). So the file is the trail, not a snapshot of result files that the
next run replaces.

**What the owner must hear about is a flag** (`flags`): a change reverted and never
relanded, a PR closed without merging and not superseded, a stage red for longer than
`STUCK`, a QA batch reported. `change_audit.py ack <project> <number> --why` puts a
person's reason beside the flags it saw; a new flag shows again.

Tested in `tests/test_change_log.py`.
"""

from __future__ import annotations

import datetime as _dt
import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
STATE_DIR = Path("logs") / "changes"

STAGES = ("ci", "e2e", "medium", "health", "deploy", "qa")
STAGE_NAMES = {
    "ci": "CI",
    "e2e": "E2E",
    "medium": "Medium",
    "health": "Health",
    "deploy": "Deployed",
    "qa": "QA",
}
PASSED, FAILED, PENDING, NA = "passed", "failed", "pending", "n/a"
REPORTED = "reported"  # robo QA failed the batch twice

# Kinds of record. A bookkeeping one is the machine's own: tidy, release, adoption,
# Dependabot; a direct one is a commit on the default branch that came with no PR.
CHANGE, FIX, QA_FIX, REVERT, RELAND = "change", "fix", "qa-fix", "revert", "reland"
BOOKKEEPING, DIRECT = "bookkeeping", "direct"
MERGED, CLOSED, OPEN = "merged", "closed", "open"

VIEW_DAYS = 30
STUCK = _dt.timedelta(hours=24)
BODY_SHOWN = 1500


def path_for(project: str, root: Path = REPO_ROOT) -> Path:
    return root / STATE_DIR / f"{project}.json"


def empty(project: str) -> dict:
    """A project's log before its first audit."""
    return {
        "project": project,
        "since": "",
        "fetched": "",
        "tiers": {},
        "qa_start": "",
        "through": {},
        "records": {},
    }


def load(project: str, root: Path = REPO_ROOT) -> dict:
    """The project's log; an empty one where there is none or it will not read."""
    try:
        data = json.loads(path_for(project, root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return empty(project)
    if not isinstance(data, dict) or not isinstance(data.get("records"), dict):
        return empty(project)
    return {**empty(project), **data}


def save(log: dict, root: Path = REPO_ROOT) -> Path:
    path = path_for(log["project"], root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(log, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)
    return path


def projects(root: Path = REPO_ROOT) -> list[str]:
    base = root / STATE_DIR
    return sorted(p.stem for p in base.glob("*.json")) if base.is_dir() else []


def parse_time(stamp: object) -> _dt.datetime | None:
    """An ISO stamp as an aware time, a naive one read as UTC; None when it is not one."""
    try:
        moment = _dt.datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=_dt.UTC)


# --- chains ----------------------------------------------------------------------------------


def root_of(records: dict, key: str) -> str:
    """The record `key`'s chain root: its `follows`, followed to the end."""
    start, seen = key, {key}
    while (up := str(records.get(key, {}).get("follows") or "")) and up in records:
        if up in seen:  # a loop names no root; the record it started from stands alone
            return start
        seen.add(up)
        key = up
    return key


def chains(records: dict) -> dict[str, list[dict]]:
    """Every chain by its root key, its members oldest first."""
    found: dict[str, list[dict]] = {}
    for key, record in records.items():
        found.setdefault(root_of(records, key), []).append(record)
    for members in found.values():
        members.sort(key=lambda r: str(r.get("merged") or r.get("created") or ""))
    return found


def stage_status(log: dict, record: dict, stage: str) -> dict:
    """What `stage` says of `record` now: its recorded verdict, else pending or n/a."""
    seen = (record.get("stages") or {}).get(stage)
    if seen:
        return seen
    if record.get("kind") in (BOOKKEEPING,) and stage == "qa":
        return {"status": NA, "detail": "bookkeeping: not QA'd"}
    if record.get("state") != MERGED:
        return {"status": NA, "detail": f"not merged ({record.get('state')})"}
    if stage == "qa" and record.get("qa_note"):
        note = str(record["qa_note"])
        status = NA if note.startswith("before") else PENDING
        return {"status": status, "detail": note}
    if not (log.get("tiers") or {}).get(stage):
        return {"status": NA, "detail": "no result for this tier on this PC"}
    return {"status": PENDING, "detail": "no verdict yet"}


def _closed_flag(member: dict) -> list[str]:
    """A PR closed unmerged that no other PR superseded; bookkeeping ones aside."""
    if member.get("state") != CLOSED or member.get("kind") == BOOKKEEPING:
        return []
    if member.get("superseded_by"):
        return []
    return [f"{member.get('key', '')} was closed without merging: {member.get('title', '')}"]


def _revert_flag(member: dict, members: list[dict]) -> list[str]:
    """A merged revert of a chain member with no reland merged after it."""
    if member.get("kind") != REVERT or member.get("state") != MERGED:
        return []
    if member.get("follows") not in {m["key"] for m in members}:
        return []
    after = str(member.get("merged", ""))
    for other in members:
        relanded = other.get("kind") == RELAND and other.get("state") == MERGED
        if relanded and str(other.get("merged", "")) > after:
            return []
    return [f"{member['follows']} was reverted by {member.get('key', '')} and not relanded"]


def _stage_flag(number: str, stage: str, seen: dict, now: _dt.datetime) -> list[str]:
    """A QA batch reported, or a stage red for at least `STUCK`."""
    if seen.get("status") == REPORTED:
        return [f"{number}: robo QA failed twice: {seen.get('detail', '')}"]
    if seen.get("status") != FAILED:
        return []
    since = parse_time(seen.get("at"))
    if since is None or now - since < STUCK:
        return []
    return [
        f"{number}: {STAGE_NAMES[stage]} red since {since:%Y-%m-%d %H:%M} "
        f"at {str(seen.get('sha', ''))[:9]}: {seen.get('detail', '')}"
    ]


def flags(log: dict, members: list[dict], now: _dt.datetime) -> list[str]:
    """What the owner must hear about this chain, as sentences."""
    said: list[str] = []
    for member in members:
        said += _closed_flag(member) + _revert_flag(member, members)
        stages = member.get("stages") or {}
        for stage in STAGES:
            said += _stage_flag(member.get("key", ""), stage, stages.get(stage) or {}, now)
    return said


def _member_view(log: dict, record: dict) -> dict:
    body = str(record.get("body") or "")
    return {
        "key": record.get("key"),
        "number": record.get("number"),
        "title": record.get("title", ""),
        "url": record.get("url", ""),
        "branch": record.get("branch", ""),
        "state": record.get("state", ""),
        "kind": record.get("kind", ""),
        "merged": record.get("merged") or record.get("closed") or record.get("created") or "",
        "sha": str(record.get("sha", ""))[:12],
        "link_why": record.get("link_why", ""),
        "body": body[:BODY_SHOWN] + ("…" if len(body) > BODY_SHOWN else ""),
        "stages": {stage: stage_status(log, record, stage) for stage in STAGES},
    }


def _chain_state(latest: dict, open_flags: list[str]) -> str:
    """fail while flagged or red, warn while pending or open, else ok."""
    statuses = [s["status"] for s in latest["stages"].values()]
    if open_flags or FAILED in statuses or REPORTED in statuses:
        return "fail"
    if PENDING in statuses or latest["state"] == OPEN:
        return "warn"
    return "ok"


def chain_view(log: dict, root_key: str, members: list[dict], now: _dt.datetime) -> dict:
    """One change as the page draws it: its root, its state now, its members."""
    root = log["records"][root_key]
    raised = flags(log, members, now)
    acked = root.get("acked") or {}
    open_flags = [flag for flag in raised if flag not in (acked.get("flags") or [])]
    shown = [_member_view(log, member) for member in members]
    merged = [m for m in shown if m["state"] == MERGED]
    latest = merged[-1] if merged else shown[-1]
    return {
        "project": log["project"],
        "key": root_key,
        "title": root.get("title", ""),
        "url": root.get("url", ""),
        "kind": root.get("kind", ""),
        "bookkeeping": all(m["kind"] in (BOOKKEEPING,) for m in shown),
        "last": max(str(m["merged"]) for m in shown),
        "state": _chain_state(latest, open_flags),
        "flags": open_flags,
        "acked": acked if acked else None,
        "stages": latest["stages"],
        "members": shown,
    }


def view(root: Path = REPO_ROOT, now: _dt.datetime | None = None) -> dict:
    """Every recent change, newest first, and every one still flagged at any age.

    Read off the files alone: the dashboard's worker thread calls this, never a request.
    """
    now = now or _dt.datetime.now(_dt.UTC)
    horizon = now - _dt.timedelta(days=VIEW_DAYS)
    shown, names = [], []
    for name in projects(root):
        log = load(name, root)
        names.append({"project": name, "fetched": log.get("fetched", ""), "since": log["since"]})
        for root_key, members in chains(log["records"]).items():
            chain = chain_view(log, root_key, members, now)
            last = parse_time(chain["last"])
            if chain["flags"] or (last is not None and last >= horizon):
                shown.append(chain)
    shown.sort(key=lambda chain: chain["last"], reverse=True)
    attention = sum(1 for chain in shown if chain["flags"])
    return {"projects": names, "changes": shown, "attention": attention}
