"""Measure for checks/release-resumes-dead-run.toml: how long the fix pass held off a release.

Reads the fix pass's history (`logs/fix-pass.history.jsonl` in the devkit checkout) from
`SINCE` on, the deploy of devkit #1183, and devkit's release PRs from GitHub, and prints
two `name = value` lines:

- `inflight_refusals`: passes that refused to start a release because a release PR was
  "already in flight", counting only a PR that outlived its run: one open longer than a
  run's claim lasts. A healthy release is refused over too, for the five minutes its PR is
  open, and says nothing about a dead one;
- `longest_hold_minutes`: for the release PR held longest, whether or not its run is known
  to have died, the minutes from its first such refusal to its last.

Stdlib only: `acceptance.py` runs it with the machine's Python.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import subprocess
import sys
from pathlib import Path

SINCE = dt.datetime(2026, 12, 19, 19, 0, tzinfo=dt.UTC)
IN_FLIGHT = re.compile(r"release PR #(\d+) is already in flight")
RELEASE_PREFIX = "release/"
# `job_claims.TTL` for a release: past it, whoever ran the pipeline is gone.
CLAIM_TTL = dt.timedelta(hours=1, minutes=30)
GH_TIMEOUT = 60
LISTED = "1000"


def holds(lines: list[str], since: dt.datetime = SINCE) -> dict[int, list[dt.datetime]]:
    """When each release PR was refused as in flight, from `since` on."""
    seen: dict[int, list[dt.datetime]] = {}
    for line in lines:
        try:
            row = json.loads(line)
            when = dt.datetime.fromisoformat(str(row["when"]))
        except (ValueError, KeyError, TypeError):
            continue
        found = IN_FLIGHT.search(str(row.get("release") or ""))
        if found and when >= since:
            seen.setdefault(int(found.group(1)), []).append(when)
    return seen


def outlived(prs: list[dict], now: dt.datetime) -> set[int]:
    """The release PRs open longer than `CLAIM_TTL`, one still open judged at `now`."""
    found = set()
    for pr in prs:
        if not str(pr["headRefName"]).startswith(RELEASE_PREFIX):
            continue
        opened = dt.datetime.fromisoformat(pr["createdAt"])
        closed = dt.datetime.fromisoformat(pr["closedAt"]) if pr["closedAt"] else now
        if closed - opened > CLAIM_TTL:
            found.add(int(pr["number"]))
    return found


def release_prs(checkout: Path) -> list[dict]:
    """Every release PR opened since `SINCE`'s day. RuntimeError, in `gh`'s own words, when
    GitHub does not say."""
    argv = ["gh", "pr", "list", "--state", "all", "--limit", LISTED]
    argv += ["--search", f"head:{RELEASE_PREFIX} created:>={SINCE.date()}"]
    argv += ["--json", "number,headRefName,createdAt,closedAt"]
    try:
        done = subprocess.run(
            argv,
            cwd=str(checkout),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=GH_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"gh pr list: {exc}") from exc
    if done.returncode != 0:
        raise RuntimeError(f"gh pr list exited {done.returncode}: {done.stderr.strip()}")
    return json.loads(done.stdout)


def readings(seen: dict[int, list[dt.datetime]], dead: set[int]) -> dict[str, int]:
    spans = [(max(stamps) - min(stamps)).total_seconds() / 60 for stamps in seen.values()]
    return {
        "inflight_refusals": sum(len(stamps) for pr, stamps in seen.items() if pr in dead),
        "longest_hold_minutes": round(max(spans, default=0)),
    }


def main(argv: list[str]) -> int:
    checkout = Path(argv[1])
    history = checkout / "logs" / "fix-pass.history.jsonl"
    try:
        lines = history.read_text(encoding="utf-8").splitlines()
        dead = outlived(release_prs(checkout), dt.datetime.now(dt.UTC))
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"error: cannot read {history} or the release PRs: {exc}")
        return 1
    for name, value in readings(holds(lines), dead).items():
        print(f"{name} = {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
