#!/usr/bin/env python3
"""What the dashboard gateway does about a dashboard that did not start.

On 2026-12-25 desktop-b9fc8vp booted, photolab was opened two minutes later, and its wake
failed because Docker was not up yet. Docker came up a quarter of an hour on, and the page
still showed the error an hour later: only a page load starts a dashboard, and nothing but
the person looking at it knew it had failed. So, for a dashboard this PC runs:

- **Docker not answering is waited out** (`engine_down`, `ENGINE_WAIT`), and the page being
  watched starts by itself once it answers.
- **Any other failure is tried again** by the gateway's own clock (`Failures.due`).
- **One that lasts is put on the harness ledger** (`report`), whose `KIND` rows send a
  fixer (`fix_backlog.sends`). Docker being down is one row, whichever dashboards it stops.

An app being changed (`app_views.py`) has none of this: a half-made edit breaks it on
purpose. Nor has a dashboard another PC runs, whose own gateway does all of it there.

Tested in `tests/test_dashboard_failures.py`, and through the gateway in
`tests/test_dashboards.py`.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import box_teardown
import fix_findings
import sweep

KIND = "dashboard-down"

# How long a page load waits for Docker, and how often it asks. Docker Desktop takes up to
# five minutes from a boot, and `collectors.py` waits two before starting an absent one.
ENGINE_WAIT = 10 * 60
ENGINE_PAUSE = 5
ENGINE_PROBE = ("docker", "version", "--format", "{{.Server.Version}}")
ENGINE_PROBE_SECONDS = 15
ENGINE_DOWN = "Docker is not answering on this PC"

# How long after a failure it is tried again, and how long it has failed for once it is a
# fixer's. After that a broken build is tried hourly, which is what finds it fixed; Docker
# is asked about as often as before, since it comes back by itself.
RETRY_SECONDS = 15 * 60
LASTS_SECONDS = 30 * 60
SLOW_RETRY_SECONDS = 60 * 60


def engine_down(said: str) -> bool:
    """Whether a failed start's output says Docker's engine is not there."""
    return box_teardown.engine_unreachable(said)


def engine_answers() -> bool:
    try:
        done = sweep.run_bounded(list(ENGINE_PROBE), ENGINE_PROBE_SECONDS)
    except OSError:
        return False
    return done.returncode == 0 and bool((done.stdout or "").strip())


@dataclass
class Failures:
    """One dashboard's failed starts since it last served."""

    clock: Callable[[], float]
    since: float | None = None
    last: float = 0.0
    engine: bool = False
    reported: float | None = None

    def failed(self, *, engine: bool = False) -> None:
        self.last = self.clock()
        self.engine = engine
        if self.since is None:
            self.since = self.last

    def clear(self) -> None:
        self.since = self.reported = None

    @property
    def seconds(self) -> float:
        """How long it has been failing, as of its last try."""
        return 0.0 if self.since is None else self.last - self.since

    def lasting(self) -> bool:
        return self.seconds >= LASTS_SECONDS

    def owes_report(self) -> bool:
        """Whether to report it now; asking counts as reporting. Hourly at most, since an
        open tab can have it tried every few seconds."""
        now = self.clock()
        said = self.reported is not None and now - self.reported < SLOW_RETRY_SECONDS
        if said or not self.lasting():
            return False
        self.reported = now
        return True

    def due(self) -> bool:
        """Whether to try it again now."""
        if self.since is None:
            return False
        wait = SLOW_RETRY_SECONDS if self.lasting() and not self.engine else RETRY_SECONDS
        return self.clock() - self.last >= wait


class Recovery:
    """What one dashboard does about its failed starts. `machinery` is the gateway's
    `dashboards.Machinery`."""

    def __init__(self, project: str, output: Path, log: Callable[[str], None], machinery: Any):
        self.project = project
        self.output = output
        self.log = log
        self.engine = machinery.engine
        self.report = machinery.report
        self.clock = machinery.clock
        self.pause = machinery.pause
        self.failures = Failures(machinery.clock)
        # What a start waits for before it is tried again; "" while none does. Any other
        # request is refused with it: an open tab sends one every few seconds.
        self.waiting = ""

    def patiently(self, start: Callable[[], int], down: type[Exception]) -> int:
        """`start`, the one a page is watching, tried again once Docker answers for as long
        as it raises `down`, up to `ENGINE_WAIT`."""
        gives_up = self.clock() + ENGINE_WAIT
        while True:
            try:
                return start()
            except down:
                if self.clock() >= gives_up:
                    raise
            self._await_engine(gives_up)

    def _await_engine(self, gives_up: float) -> None:
        self.waiting = f"{ENGINE_DOWN}; waiting for it to start"
        try:
            while not self.engine() and self.clock() < gives_up:
                self.pause(ENGINE_PAUSE)
        finally:
            self.waiting = ""

    def failed(self, why: str, *, engine: bool) -> None:
        """Count a failed start, and report it once it has lasted."""
        self.failures.failed(engine=engine)
        if self.failures.owes_report():
            self.report(self.project, why, self.output, engine=engine)
            minutes = int(self.failures.seconds // 60)
            self.log(f"{self.project}: failing for {minutes} min; on the ledger for a fixer")


def finding(project: str, why: str, *, engine: bool, evidence: str = "") -> fix_findings.Finding:
    """The ledger row for a start that keeps failing. `why` stays out of the detail, which
    has to read the same each time."""
    if engine:
        detail = "Docker does not answer, so the dashboards that need it cannot start"
        return fix_findings.Finding(KIND, "devkit", detail, evidence=evidence, command=why)
    detail = f"{project}'s dashboard does not start"
    return fix_findings.Finding(KIND, project, detail, evidence=evidence, command=why)


def report(root: Path, project: str, why: str, output: Path, *, engine: bool) -> None:
    """Put it on the ledger of the devkit checkout `root`, unless it is open there already.
    The output is copied beside the ledger: the next try overwrites it."""
    evidence = fix_findings.kept(output, root, f"dashboard-{project}")
    row = finding(project, why, engine=engine, evidence=evidence)
    fix_findings.record_all([row], fix_findings.triage.load(root), root)
