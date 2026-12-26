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
person's reason beside the flags raised by then; one raised later shows again.

**The owner reads this, so its words are the owner's.** Each result has a `label` that
says what happened (`label_of`), and a flag's `text` and `next` are plain sentences. A
commit id, a script's name or an exit code goes in the flag's `detail`, which the page
folds away. Each PC's log holds only what that PC saw; `change_fleet.py` joins them.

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
    "medium": "Full tests",
    "health": "Health",
    "deploy": "Deployed",
    "qa": "QA",
}
# What each column means, shown on the page.
STAGE_ABOUT = {
    "ci": "Automated tests on GitHub, run on every merged change.",
    "e2e": "The app used from end to end on one of your PCs, while it is idle.",
    "medium": "The project's whole test suite, run on one of your Windows PCs.",
    "health": "Whether the installed programs are running without crashes, and fixes you asked for still hold.",
    "deploy": "Installed on the PC that uses it. Most projects have nothing to install.",
    "qa": "An AI tester used the change and compared it with its description.",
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


def label_of(stage: str, status: str) -> str:
    """A recorded verdict in a word or two."""
    if status == PASSED:
        return "deployed" if stage == "deploy" else "passed"
    # A verdict recorded as n/a is a red from before the trail could say whose it was.
    return {FAILED: "failed", REPORTED: "failed twice"}.get(status, "not tracked")


def _qa_note_status(note: str) -> dict:
    """Where a change with no QA verdict stands, off `change_verdicts.qa_note`."""
    if note.startswith("before"):
        return {"status": NA, "label": "not tracked", "detail": note}
    if note.startswith("a QA session"):
        return {"status": PENDING, "label": "running", "detail": note}
    label = "being fixed" if note.startswith("QA failed") else "pending"
    return {"status": PENDING, "label": label, "detail": note}


# Why a stage no PC has ever had a result for has none.
UNUSED = {
    "deploy": ("nothing to install", "This project has no install step, or none has run yet."),
    "qa": ("not started", "The AI tester has not started on this project yet."),
}


def stage_status(log: dict, record: dict, stage: str) -> dict:
    """What `stage` says of `record` now: its recorded verdict, else pending or n/a, each
    with the `label` the page shows."""
    seen = (record.get("stages") or {}).get(stage)
    if seen:
        return {**seen, "label": label_of(stage, str(seen.get("status", "")))}
    if record.get("kind") in (BOOKKEEPING,) and stage == "qa":
        return {"status": NA, "label": "not needed", "detail": "A routine update: not QA'd."}
    if record.get("state") != MERGED:
        why = f"Runs only on merged changes; this one is {record.get('state')}."
        return {"status": NA, "label": "not merged", "detail": why}
    if stage == "qa" and record.get("qa_note"):
        return _qa_note_status(str(record["qa_note"]))
    if not (log.get("tiers") or {}).get(stage):
        label, why = UNUSED.get(stage, ("not set up", "No PC has run this for the project."))
        return {"status": NA, "label": label, "detail": why}
    return {"status": PENDING, "label": "pending", "detail": "No result yet."}


# One thing the owner must hear: `label` for the table, `text` and `next` in plain words,
# `detail` the raw output, and `raised` when it became true.
Flag = dict[str, str]


def _closed_flag(member: dict) -> list[Flag]:
    """A PR closed unmerged that no other PR superseded; bookkeeping ones aside."""
    if member.get("state") != CLOSED or member.get("kind") == BOOKKEEPING:
        return []
    if member.get("superseded_by"):
        return []
    return [
        {
            "label": "never merged",
            "text": f"{member.get('key', '')} was closed without being merged, so its change is not in the project.",
            "next": "If you still want it, ask for it again. If not, there is nothing to do.",
            "detail": str(member.get("title", "")),
            "raised": str(member.get("closed") or member.get("created") or ""),
        }
    ]


def _revert_flag(member: dict, members: list[dict]) -> list[Flag]:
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
    return [
        {
            "label": "undone",
            "text": f"{member['follows']} was merged, then undone by {member.get('key', '')}, and never put back.",
            "next": "If you still want it, ask for it again. If not, there is nothing to do.",
            "detail": str(member.get("title", "")),
            "raised": after,
        }
    ]


# What each stage's lasting red means, in the owner's words.
STAGE_FAILING = {
    "ci": "the automated tests on GitHub have failed",
    "e2e": "the end-to-end test on your PC has failed",
    "medium": "the full test suite has failed",
    "health": "the health check of the installed programs has failed",
    "deploy": "installing it on your PC has failed",
    "qa": "the AI tester has found it not working",
}


def _stage_flag(number: str, stage: str, seen: dict, now: _dt.datetime) -> list[Flag]:
    """A QA batch reported, or a stage red for at least `STUCK`."""
    detail = str(seen.get("detail", ""))
    if seen.get("status") == REPORTED:
        return [
            {
                "label": "QA failed twice",
                "text": f"The AI tester could not confirm that {number} works, after two tries.",
                "next": "devkit has stopped trying. Try the change yourself, or ask for it to be looked at.",
                "detail": detail,
                "raised": str(seen.get("at", "")),
            }
        ]
    if seen.get("status") != FAILED:
        return []
    since = parse_time(seen.get("at"))
    if since is None or now - since < STUCK:
        return []
    return [
        {
            "label": f"{STAGE_NAMES[stage]} failing",
            "text": f"Since {since:%b} {since.day}, {STAGE_FAILING[stage]} with {number} included.",
            "next": "One run covers every change merged since the run before, so this one may not "
            "be the cause. devkit sends fixers at failures by itself.",
            "detail": f"at commit {str(seen.get('sha', ''))[:9]}: {detail}",
            "raised": (since + STUCK).isoformat(),
        }
    ]


def unseen(raised: list[Flag], acked: dict) -> list[Flag]:
    """The flags raised after the owner marked the chain as seen (`acked`). By time, not
    wording: the PC that recorded the ack may not have held the result behind a flag."""
    if not acked:
        return raised
    at = parse_time(acked.get("at"))
    if at is None:
        return []
    return [f for f in raised if (when := parse_time(f["raised"])) is not None and when > at]


def flags(log: dict, members: list[dict], now: _dt.datetime) -> list[Flag]:
    """What the owner must hear about this chain."""
    said: list[Flag] = []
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


def _chain_state(latest: dict, open_flags: list[Flag]) -> str:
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
    acked = root.get("acked") or {}
    open_flags = unseen(flags(log, members, now), acked)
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
    """`view_of` this PC's own files, which is what `change_audit.py list` prints."""
    return view_of([load(name, root) for name in projects(root)], now or _dt.datetime.now(_dt.UTC))


def view_of(logs: list[dict], now: _dt.datetime) -> dict:
    """Every recent change in `logs`, newest first, and every one still flagged at any age.

    The dashboard's worker thread calls this, never a request.
    """
    horizon = now - _dt.timedelta(days=VIEW_DAYS)
    shown, names = [], []
    for log in logs:
        name = log["project"]
        names.append({"project": name, "fetched": log.get("fetched", ""), "since": log["since"]})
        for root_key, members in chains(log["records"]).items():
            chain = chain_view(log, root_key, members, now)
            last = parse_time(chain["last"])
            if chain["flags"] or (last is not None and last >= horizon):
                shown.append(chain)
    shown.sort(key=lambda chain: chain["last"], reverse=True)
    attention = sum(1 for chain in shown if chain["flags"])
    stages = [{"key": s, "name": STAGE_NAMES[s], "about": STAGE_ABOUT[s]} for s in STAGES]
    return {"projects": names, "stages": stages, "changes": shown, "attention": attention}
