"""Measure for checks/laptop-coding-jobs-only.toml: does the owner's laptop run its coding
jobs, none of the others, and without the dashboard calling that a fault?

    laptop_coding_jobs.py CHECKOUT

Reads what the dashboard's page reads, and asks alex-pc's scheduler over SSH. Prints:

- `laptop_on_page`: 1 when the page came back with a row for alex-pc, else 0;
- `jobs_blamed`: the jobs that row calls disabled;
- `other_jobs_on`: the jobs of `NOT_CODING` its scheduler holds enabled. 0 while the page
  says the laptop is off, and left out when it is on and could not be asked.

`NOT_CODING` is written from the request and not read from `machine_jobs.py`, which is what
is being measured. Stdlib only: `acceptance.py` runs it with the machine's Python.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import taken_step_gone as page

LAPTOP = "alex-pc"
# Scrapers, test runs, unattended sessions and releases: work another PC does.
NOT_CODING = (
    "devkit-after-merge",
    "devkit-collectors",
    "devkit-fix-pass",
    "devkit-local-e2e",
    "devkit-medium-tier",
    "devkit-rc-servers",
    "devkit-release",
    "devkit-upgrade-projects",
)
DISABLED = ": disabled"

# Prints the names of one PC's enabled devkit jobs, as its last line. A scheduler that
# answered with no job at all did not answer.
ASK = """
import json, sys
from pathlib import Path
root = Path({root!r})
root = root if root.is_absolute() else Path.home() / root
sys.path.insert(0, str(root / "scripts"))
import schedule_health
jobs = schedule_health.query()
print(json.dumps(sorted(job.name for job in jobs if job.enabled) if jobs else None))
"""


def laptop_row(state: dict) -> dict | None:
    """alex-pc's row on the page's fleet strip, once it is not still being asked."""
    for machine in state.get("machines") or []:
        if str(machine.get("host", "")).lower() == LAPTOP and not machine.get("pending"):
            return machine
    return None


def blamed(row: dict) -> list[str]:
    """What the page holds against the laptop for a job that is switched off."""
    return [str(why) for why in row.get("why") or [] if DISABLED in str(why)]


def enabled_there(checkout: Path) -> list[str] | None:
    """The devkit jobs the laptop's scheduler holds enabled; None when it could not say."""
    argv, root = page.argv_for(LAPTOP, checkout)
    try:
        done = subprocess.run(
            argv,
            input=ASK.format(root=root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=page.TIMEOUT,
            check=False,
            creationflags=page.NO_WINDOW,
        )
        said = json.loads(done.stdout.strip().splitlines()[-1])
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None
    return said if isinstance(said, list) else None


def main(checkout: Path, sleep=time.sleep) -> int:
    row = laptop_row(page.page_state())
    waited = 0
    # A page just opened has not heard from the other PCs yet.
    while row is None and waited < page.SETTLE:
        sleep(page.RETRY)
        waited += page.RETRY
        row = laptop_row(page.page_state())
    print(f"laptop_on_page = {int(row is not None)}")
    if row is None:
        return 0
    print(f"jobs_blamed = {len(blamed(row))}")
    on = [] if row.get("offline") else enabled_there(checkout)
    if on is not None:
        print(f"other_jobs_on = {len(set(on) & set(NOT_CODING))}")
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).parents[1]))
