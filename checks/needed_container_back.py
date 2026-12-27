"""Measure for checks/needed-container-back-mid-run.toml: is a container back mid-run noticed.

Asks the checkout's own `acceptance.needs_down` about every container this PC's Docker runs,
as if a check that needs it had begun `MARGIN` seconds before the container's real start, then
`MARGIN` after. Starts and stops nothing. Prints three `name = value` lines:

- `containers_read`: running containers whose start time Docker gave;
- `late_starts_missed`: read as up all along by the run that began before they started;
- `early_starts_blamed`: read as started mid-run by the run that began after.

Stdlib only: `acceptance.py` runs it with the machine's Python.
"""

from __future__ import annotations

import datetime as dt
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

# Far under the second a start's fraction can hide, far over a POSIX float's rounding.
MARGIN = 0.001
STARTS = ["docker", "ps", "--format", "{{.Names}}"]
INSPECT = ["docker", "inspect", "--format", "{{.Name}} {{.State.StartedAt}}"]


def started(text: str) -> dict[str, float]:
    """Each container of an `INSPECT` answer with its start, a POSIX time."""
    pairs = (line.strip().lstrip("/").split(" ", 1) for line in text.splitlines() if line.strip())
    return {name: dt.datetime.fromisoformat(at).timestamp() for name, at in pairs}


def judge(starts: dict[str, float], down: Callable[[str, float], str]) -> tuple[int, int, int]:
    """The three counts, `down(name, began)` being what a check that needs `name` is told."""
    missed = sum(not down(name, at - MARGIN) for name, at in starts.items())
    blamed = sum(bool(down(name, at + MARGIN)) for name, at in starts.items())
    return len(starts), missed, blamed


def report(read: int, missed: int, blamed: int) -> str:
    return (
        f"containers_read = {read}\nlate_starts_missed = {missed}\nearly_starts_blamed = {blamed}"
    )


def main(argv: list[str]) -> int:
    checkout = Path(argv[1]).resolve()
    sys.path[:0] = [str(checkout / "scripts"), str(checkout / "scripts" / "hooks")]
    import acceptance
    import sweep

    def ask(command: list[str]) -> str:
        return sweep.run_bounded(command, 60.0, cwd=str(checkout)).stdout or ""

    def down(name: str, began: float) -> str:
        check = SimpleNamespace(needs=(name,))
        return acceptance.needs_down(check, checkout, sweep.run_bounded, began)

    names = ask(STARTS).split()
    print(report(*judge(started(ask([*INSPECT, *names])) if names else {}, down)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
