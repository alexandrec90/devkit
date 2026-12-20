"""Measure for checks/pinned-check-measured-off-owner.toml: does a PC tend a check pinned
to it in a project it does not own?

devkit #1186 promises that DESKTOP-ML5F3PJ, which `devkit.localE2e` does not assign
devkit to, measures devkit's `checks/session-test-runs.toml` (pinned there by `on`), and
never runs devkit's own `scripts/health.py`, which belongs to the owner. Both halves live
on that PC, so this reads them over SSH and prints three `name = value` lines:

- `reached`: 1 when the pinned PC answered, else 0;
- `measured`: 1 when the pinned PC holds a `measured.json` for the check, else 0;
- `owner_health_runs`: `health devkit:` lines in the pinned PC's local-e2e log, which is
  the owner's step run on the wrong PC.

Stdlib only: `acceptance.py` runs it with the machine's Python.
"""

from __future__ import annotations

import subprocess
import sys

HOST = "desktop-ml5f3pj"
DEVKIT = r"C:\Users\alexa\vs-code\devkit"
MEASURED = DEVKIT + r"\logs\acceptance\devkit\session-test-runs\measured.json"
LOG = DEVKIT + r"\logs\scheduled-local-e2e.log"
# Printed between the two answers, so one SSH round trip reads both.
SEPARATOR = "==8<=="


def remote_command() -> str:
    """One `cmd.exe` line for the pinned PC: whether the result exists, then its log."""
    return f'if exist "{MEASURED}" (echo measured) & echo {SEPARATOR} & type "{LOG}"'


def readings(reached: bool, output: str) -> dict[str, int]:
    """The three counts, from what the pinned PC printed."""
    if not reached:
        return {"reached": 0, "measured": 0, "owner_health_runs": 0}
    head, _, log = output.partition(SEPARATOR)
    owner = sum(1 for line in log.splitlines() if line.startswith("health devkit:"))
    return {
        "reached": 1,
        "measured": int("measured" in head.split()),
        "owner_health_runs": owner,
    }


def main() -> int:
    try:
        done = subprocess.run(
            ["ssh", "-o", "ConnectTimeout=15", "-o", "BatchMode=yes", HOST, remote_command()],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        reached = done.returncode != 255  # ssh's own failure; a missing `type` file is 1
        output = done.stdout
    except (OSError, subprocess.TimeoutExpired):
        reached, output = False, ""
    for name, value in readings(reached, output).items():
        print(f"{name} = {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
