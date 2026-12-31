"""Measure for checks/fixers-run-on-token.toml: do this PC's fixers run on the fixer token?

Reads what each launch left in its tree (`logs/fix-launch.json`) and the transcript of the
session it started, for launches made after the token was saved. Prints three
`name = value` lines: `sessions_on_token`, `sessions_without_token`, `token_refusals`.

Prints counts alone, never the token, which it does not read. Shares no code with the
launcher it judges. Stdlib only: `acceptance.py` runs it with the machine's Python.

    python checks/fixers_on_token.py <the deployed devkit checkout>
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

TOKEN = Path(".devkit") / "fixer-login" / "settings.json"
LAUNCHES = ("*/.claude/worktrees/*/logs/fix-launch.json", ".worktrees/*/logs/fix-launch.json")
REFUSED = "authentication_failed"


def replies(transcripts: Path, session: str) -> list[dict]:
    """Each reply in the session whose id starts with `session`, oldest first."""
    found = []
    for path in sorted(transcripts.glob(f"*/{session}*.jsonl")):
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("type") == "assistant":
                found.append(row)
    return found


def readings(projects: Path, home: Path) -> dict[str, int]:
    counts = {"sessions_on_token": 0, "sessions_without_token": 0, "token_refusals": 0}
    token = home / TOKEN
    if not token.is_file():
        return counts
    saved = token.stat().st_mtime
    for path in (found for pattern in LAUNCHES for found in projects.glob(pattern)):
        try:
            if path.stat().st_mtime <= saved:
                continue
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if record.get("returncode") != 0 or not record.get("session"):
            continue
        if str(token) not in record.get("argv", []):
            counts["sessions_without_token"] += 1
            continue
        said = replies(home / ".claude" / "projects", str(record["session"]))
        if said and said[-1].get("error") == REFUSED:
            counts["token_refusals"] += 1
        elif any(not row.get("isApiErrorMessage") for row in said):
            counts["sessions_on_token"] += 1
    return counts


def main(argv: list[str]) -> int:
    for name, value in readings(Path(argv[0]).resolve().parent, Path.home()).items():
        print(f"{name} = {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
