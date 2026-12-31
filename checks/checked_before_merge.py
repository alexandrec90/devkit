"""Measure for checks/checked-before-merge.toml: did CI pass on each PR before it merged?

Asks GitHub, sharing no code with what merges. Prints three `name = value`
lines:

- `merged_checked`: PRs merged in the last `WINDOW` once CI had passed;
- `merged_unchecked`: PRs merged in the last `WINDOW` whose head commit had no green `PR Gate`
  run finished by the merge;
- `slowest_merge_after_green_minutes`: the longest any of the others waited once CI passed.

Starts at the commit that put `"*"` in `[delivery] guarded`, and leaves out the fix pass's
reverts and release PRs, which wait for no gate. GitHub out of reach prints nothing.
"""

from __future__ import annotations

import datetime as dt
import json
import subprocess
import sys
from pathlib import Path

REPO = "alexandrec90/devkit"
GATE = "PR Gate"
EXEMPT = ("agent/revert-", "release/")
WINDOW = dt.timedelta(days=7)
SWITCH = 'guarded = ["*"]'
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def run(*argv: str) -> str:
    done = subprocess.run(
        argv,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=True,
        creationflags=NO_WINDOW,
    )
    return done.stdout


def api(path: str) -> dict | list:
    return json.loads(run("gh", "api", f"repos/{REPO}/{path}"))


def when(stamp: str) -> dt.datetime:
    return dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def switched_on() -> dt.datetime | None:
    """When the setting landed on the default branch; None while it has not."""
    where = str(Path(__file__).resolve().parents[1])
    log = run("git", "-C", where, "log", "--format=%cI", "-S", SWITCH, "--", ".devkit.toml")
    return when(log.split()[-1]) if log.split() else None


def green_at(runs: list[dict]) -> dt.datetime | None:
    """When the gate first passed, of the workflow runs on one commit."""
    passed = [
        when(row["updated_at"])
        for row in runs
        if row.get("name") == GATE and row.get("conclusion") == "success"
    ]
    return min(passed, default=None)


def measure(prs: list[dict], since: dt.datetime, runs_on) -> dict[str, int]:
    """The three counts over the PRs merged after `since`; `runs_on(sha)` lists a commit's runs."""
    checked, unchecked, slowest = 0, 0, 0
    for pr in prs:
        if not pr.get("merged_at") or pr["head"]["ref"].startswith(EXEMPT):
            continue
        merged = when(pr["merged_at"])
        if merged <= since:
            continue
        passed = green_at(runs_on(pr["head"]["sha"]))
        if passed is None or passed > merged:
            unchecked += 1
        else:
            checked += 1
            slowest = max(slowest, int((merged - passed).total_seconds() // 60))
    return {
        "merged_checked": checked,
        "merged_unchecked": unchecked,
        "slowest_merge_after_green_minutes": slowest,
    }


def merged_prs(since: dt.datetime) -> list[dict]:
    """The closed PRs into the default branch that moved after `since`, every page of them."""
    found: list[dict] = []
    for page in range(1, 11):
        query = f"state=closed&base=main&sort=updated&direction=desc&per_page=100&page={page}"
        listed = api(f"pulls?{query}")
        found += listed
        if len(listed) < 100 or when(listed[-1]["updated_at"]) < since:
            break
    return found


def main() -> int:
    on = switched_on()
    if on is None:
        print(f"{SWITCH} is not in .devkit.toml's history", file=sys.stderr)
        return 1
    # The commit that turns it on was itself merged a moment before its own commit time says.
    since = max(on + dt.timedelta(minutes=1), dt.datetime.now(dt.UTC) - WINDOW)
    found = measure(
        merged_prs(since),
        since,
        lambda sha: api(f"actions/runs?head_sha={sha}&per_page=100")["workflow_runs"],
    )
    for name, value in found.items():
        print(f"{name} = {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
