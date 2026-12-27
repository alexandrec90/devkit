"""Measure for checks/after-merge-trees-let-go.toml: are after-merge trees whose attempt a
later one replaced let go?

The check feeds this file to the Python of desktop-b9fc8vp over SSH, so it is one file,
stdlib only, and imports nothing of devkit's.

What was let go is counted from Claude Code's transcripts, which outlive the tree they were
written in. No log keeps it: `fix-pass.log` is overwritten each pass, and the history the
check used to search never held the line, so it would have waited for good. A superseded
attempt is a session in an `after-merge-<task>-<MMDD>` tree that ended on the login's
refusal, with a session in a later tree of the same task. Prints four `name = value` lines:

- `let_go`: superseded attempts past the clock whose tree is gone;
- `superseded_standing`: those whose tree still stands;
- `unmarked_past_let_go`: trees four days old, no outcome, whose stamp has no death on it;
- `marked_unreaped`: trees five days old whose stamp has a death the reaper takes.
"""

from __future__ import annotations

import datetime as _dt
import json
import re
from pathlib import Path

# The first send of the trees the audit found. An attempt before it was read back by the
# queue and marked there, so its reap says nothing about the let-go.
SINCE = _dt.datetime(2026, 12, 14, tzinfo=_dt.UTC)
# A day past the queue's own clock (`after_merge.UNCLAIMED_AFTER_DAYS`, 3), and a day more
# for the reaper's quiet hours.
MARKED_BY_DAYS = 4
REAPED_BY_DAYS = 5
# `session_trees.STILLBORN`: the deaths the reaper takes.
STILLBORN = (
    "never started",
    "logged out",
    "refused as an untrusted workspace",
    "refused its prompt by a hook",
)
LOGIN_REFUSED = "authentication_failed"  # `fix_reports.LOGIN_REFUSED`
TREE = re.compile(
    r"^(?P<tree>(?P<task>.*[\\/]\.claude[\\/]worktrees[\\/]after-merge-.+?)-\d{4}(?:-\d+)?)(?:[\\/]|$)"
)


def _records(path: Path) -> list[dict]:
    records = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def attempt(records: list[dict]) -> tuple[str, str, _dt.datetime, bool] | None:
    """`(its task, its tree, when it began, whether the login refused it)` of one session,
    None for one that sat in no after-merge tree or carries no time."""
    cwd = next((str(r["cwd"]) for r in records if r.get("cwd")), "")
    began = next((str(r["timestamp"]) for r in records if r.get("timestamp")), "")
    named = TREE.match(cwd)
    if not named or not began:
        return None
    said = [r for r in records if r.get("type") == "assistant"]
    refused = bool(said) and bool(said[-1].get("isApiErrorMessage"))
    refused = refused and said[-1].get("error") == LOGIN_REFUSED
    return named["task"], named["tree"], _dt.datetime.fromisoformat(began), refused


def superseded(transcripts: Path, now: _dt.datetime) -> list[Path]:
    """The tree of each refused attempt a later one replaced, sent since `SINCE` and at
    least `REAPED_BY_DAYS` ago."""
    found = []
    for path in sorted(transcripts.glob("*worktrees-after-merge-*/*.jsonl")):
        if one := attempt(_records(path)):
            found.append(one)
    due = now - _dt.timedelta(days=REAPED_BY_DAYS)
    return [
        Path(tree)
        for task, tree, began, refused in found
        if refused
        and SINCE <= began <= due
        and any(t == task and other != tree and b > began for t, other, b, _ in found)
    ]


def stamps(root: Path) -> list[dict]:
    """The dispatch stamp of every after-merge tree under `root` whose session left no
    outcome: one that shipped or wrote `fix-blocked.md` is the merged-PR reaper's."""
    kept = []
    for path in root.glob("*/.claude/worktrees/after-merge-*/logs/fix-dispatch.json"):
        logs = path.parent
        if not any(logs.glob("ship-intent*.md")) and not (logs / "fix-blocked.md").exists():
            kept.append(json.loads(path.read_text(encoding="utf-8")))
    return kept


def readings(home: Path, now: _dt.datetime) -> dict[str, int]:
    trees = superseded(home / ".claude" / "projects", now)
    aged = [
        (stamp.get("dead"), (now - _dt.datetime.fromisoformat(stamp["when"])).days)
        for stamp in stamps(home / "vs-code")
    ]
    standing = sum(tree.exists() for tree in trees)
    return {
        "let_go": len(trees) - standing,
        "superseded_standing": standing,
        "unmarked_past_let_go": sum(not dead and age >= MARKED_BY_DAYS for dead, age in aged),
        "marked_unreaped": sum(dead in STILLBORN and age >= REAPED_BY_DAYS for dead, age in aged),
    }


def main() -> int:
    for name, value in readings(Path.home(), _dt.datetime.now(_dt.UTC)).items():
        print(f"{name} = {value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
