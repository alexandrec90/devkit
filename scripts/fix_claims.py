#!/usr/bin/env python3
"""The fix pass's half of the claims: so a second PC can run `devkit.fixPass: dispatch`.

Two PCs reading one red would each send a fixer at it, since each reads the same gates
and keeps its own `dispatch.json`. So before a send the pass claims it (`job_claims`):

- **One claim per problem and commit**, in the project's repository: `fix-<digest>`, a
  digest of `fix_ledger.decision_key`, which names the failures and their commit. The
  same red at a new sha is a new key and a new claim, as it is in the ledger.
- **One machine-wide claim for the single harness session**, `harness`, in devkit's
  repository. `fix_loop.Closed.harness_busy` holds that to one per machine; this makes it
  one across machines. A pass with something to send gives back the claim of a session
  of its own that has finished (`Turn._first`), so the other PC does not sit out the TTL.
  A session at nothing but the sender's own ledger shard claims `harness-<host>`
  instead: no other PC can drain that shard, so none should wait on it.
- **One claim per ledger group**, `ledger-<digest>` in devkit's repository, of the
  group's host-free signature (`fix_backlog.group_claim`): one defect filed on two PCs
  is one group on both shards, and each PC's own-ledger claim sent a fixer at it
  (5ca4d1d2). A send with any group lost is held whole (`Turn._groups`).

A machine holding its own claim goes ahead, restamping it: its ledger, not the claim, is
what says whether this machine should send again. A claim another PC holds is a wait,
and it ends on its own at the TTL. **A machine whose Claude Code login is refused claims
nothing** and gives back what it holds: its sessions die free and are sent again every
pass, so its restamped claim would hold every other PC off for good (`Turn.held`).

**A send that opens a session is a heavy job** (`machine_role.py`): below the disk floor
it waits (`job_claims.disk_refusal`), and on a `workstation` it waits out
`job_claims.WORKER_FIRST` from its first sight before it is claimed at all, so a worker
running `devkit.fixPass: dispatch` sends it first -- but only while such a worker's
heartbeat is fresh and says it dispatches (`job_claims.live_workers`, `dispatching`): a
worker with its pass off never sends, and once held every fixer half an hour. With none,
the send goes now and its record line says why (`Turn.note`). Both waits come before the claim, so neither pushes anything.
A runtime health red waits for no worker (`on_this_machine`): its evidence is here.

**A claim that could not be made fails open.** The send goes and its record line says so
(`Turn.note`): every fixer on every project stopping for a push problem is far worse than
the rare duplicate this lets through. Queue tasks are the other way round, since a task
run twice is what they exist to avoid, and a task can wait for the next cycle.

**Nothing here may hold up a send it does not stop.** A pass with nothing to send makes no
call at all, and every call is bounded by the seconds named here and by the pass's own
deadline (`Turn._within`): `send` runs past that deadline on purpose, to record what it
held, so an unbounded fetch there is the watchdog's stop with nothing written. The one call
that runs past it is a claim's give-back (`Turn.failed`), by `GIVE_BACK_SECONDS`: held to
the deadline that had just ended the send, it never started, and origin kept the claim for
its TTL.

What this does not solve is in `scripts/CLAUDE.md`: the claim stops two sends, but the
ledgers behind it stay per machine.

Tested in `tests/test_fix_claims.py`.
"""

from __future__ import annotations

import hashlib
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fix_cycle
import fix_findings
import fix_ledger
import fix_plan
import job_claims
import sweep

CLAIMED_BY = "claimed by"  # how a held decision's reason starts, tracked by `fix_stall`
HARNESS_CLAIM = "harness"
# The fetch and push that give back a finished session's claim, on every pass with a send.
RELEASE_SECONDS = 20
# How far past the pass's deadline `Turn.failed` may run to give back every claim of one
# send. It fits the reserve beside `fix_send.SEND_GRACE_SECONDS`, held by a test.
GIVE_BACK_SECONDS = 20
# The file a workstation keeps its first sight of each send in (`job_claims.Sightings`).
SIGHTINGS = "fix"
# Why a send from a machine whose login is refused went unclaimed (`Turn.held`).
LOGIN_UNCLAIMED = "this machine's Claude Code login is refused, so the claim is left free"
# Why a send that opens a session is not sent at all: the ledger says the login is refused
# and `claude auth status` agrees (`claude_login.signed_out`), so a session would only die.
# It said "another PC may take it" for two days of 2026-12 in which no other PC sent any.
SIGNED_OUT = (
    "held: this machine's Claude Code login is refused and `claude auth status` agrees; "
    "it waits here until the login is back or another PC set to dispatch takes it"
)

host_name = fix_findings.harness_events.host_name


def on_this_machine(decision: fix_plan.Decision) -> bool:
    """Whether `decision` is a runtime health or deploy red, which no worker is waited for on.

    Its evidence -- the logs its programs wrote, the result this machine recorded -- is
    on the machine that ran the check, so a fixer on another PC cannot read it, and a
    worker never sees it to claim. tvshell's red sat "held for a worker" half an hour
    while a person's mark waited on it (32cf95b6). A deploy installs on this PC, so only
    a fixer here can install it."""
    return bool(decision.failures) and all(
        f.kind == fix_plan.LOCAL and f.workflow in MACHINE_BOUND for f in decision.failures
    )


# The `LOCAL` workflows whose evidence and remedy are on the machine that recorded them.
MACHINE_BOUND = frozenset({fix_plan.RUNTIME_HEALTH, fix_plan.DEPLOY})


def claim_of(decision: fix_plan.Decision, host: str = "") -> tuple[str, str]:
    """`(claim id, job kind)` for `decision`, sent from `host`.

    A harness session carrying nothing but `host`'s own ledger is that machine's alone
    (`own_ledger_claim`): each PC files to its own shard, so another PC's session cannot
    drain it, and the shared claim let one PC hold every other's ledger for its whole
    run of sends. desktop-ml5f3pj's 10:06 machine-apps row on 2026-12-01 waited from
    10:16 to 19:30 behind desktop-900mt6f restamping `harness` (d61eb2e4).
    """
    if decision.action == fix_plan.UPSTREAM:
        if host and all(f.kind == fix_plan.LEDGER for f in decision.failures):
            return own_ledger_claim(host), job_claims.HARNESS
        return HARNESS_CLAIM, job_claims.HARNESS
    digest = hashlib.sha256(fix_ledger.decision_key(decision).encode("utf-8")).hexdigest()
    return f"fix-{digest[: fix_ledger.KEY_DIGEST]}", job_claims.FIX


def own_ledger_claim(host: str) -> str:
    """The claim of a harness session sent at `host`'s ledger alone."""
    return f"{HARNESS_CLAIM}-{host}"


def group_claims(decision: fix_plan.Decision) -> tuple[str, ...]:
    """The claim across PCs of each ledger group `decision` carries (`Failure.claims`)."""
    return tuple(claim for f in decision.failures for claim in f.claims)


def repo_of(decision: fix_plan.Decision) -> str:
    """The checkout whose repository holds `decision`'s claim."""
    if decision.action == fix_plan.UPSTREAM:
        return fix_cycle.DEVKIT
    return decision.failures[0].project


def _git_until(path: Path, stop: float) -> job_claims.Git:
    """`sweep.git_for` ended at `stop` alone: `sweep.run_to_files`, which `sweep.until` does
    not reach, since a send the clock ended has its claim to give back past that clock."""

    def git(*args: str) -> subprocess.CompletedProcess[str]:
        argv = ["git", "-C", str(path), *args]
        left = stop - time.monotonic()
        if left <= 0:
            return subprocess.CompletedProcess(argv, sweep.TIMED_OUT, "", "not started: no time")
        return sweep.run_to_files(argv, left)

    return git


@dataclass
class Turn:
    """One `send_all`'s claims: the wait for this machine's turn, taken once, and what it
    took, so a send that failed can give its claim back."""

    root: Path
    writes: bool
    free_mb: int | None
    harness_busy: str = ""
    left: Callable[[], float] | None = None
    role: str = ""
    free_disk_mb: int | None = None
    # This machine's Claude Code login is refused (`fix_loop.login_refused`).
    login_refused: bool = False
    # ...and `claude auth status` agrees it is signed out or expired: send no session.
    signed_out: bool = False
    sightings: job_claims.Sightings = field(init=False)
    host: str = field(init=False)
    started: bool = field(init=False, default=False)
    unclaimed: dict[str, str] = field(init=False, default_factory=dict)

    def __post_init__(self) -> None:
        self.host = host_name()
        self.sightings = job_claims.Sightings(
            self.root / fix_cycle.DEVKIT, SIGHTINGS, self.host, dispatching=True
        )

    def _left(self) -> float:
        return self.left() if self.left else float("inf")

    def _within(self, seconds: float) -> AbstractContextManager[None]:
        """Every call inside ends in `seconds`, or at the pass's deadline if that is sooner."""
        return sweep.until(time.monotonic() + min(seconds, max(self._left(), 0.0)))

    def _first(self) -> None:
        """What the pass's first send costs, once: a finished session's claim, then the wait."""
        if self.started:
            return
        self.started = True
        if not self.harness_busy:
            git = sweep.git_for(self.root / fix_cycle.DEVKIT)
            with self._within(RELEASE_SECONDS):
                for claim_id in (HARNESS_CLAIM, own_ledger_claim(self.host)):
                    job_claims.release(git, claim_id, self.host)
        job_claims.wait_turn(self.free_mb, limit=self._left())

    def held(self, decision: fix_plan.Decision) -> str:
        """Why `decision` is another PC's, or "": this machine sends it, claimed or not."""
        if not self.writes:
            return ""
        claim_id, kind = claim_of(decision, self.host)
        if why := self._heavy_hold(decision, claim_id):
            return why
        self._first()
        git = sweep.git_for(self.root / repo_of(decision))
        if self.login_refused and decision.action not in fix_plan.NO_SESSION:
            # Its session dies at its first reply, and its re-send is free, so a claim
            # restamped every pass held another PC off the same red for good: d2-trader's
            # main sat red from 16:52 to 23:05 on 2026-12-02 behind desktop-900mt6f's
            # logged-out sends (4184e87a). Give back a claim already held. Where
            # `claude auth status` agrees the login is gone, send nothing: a probe per red
            # per pass was ~50 dead d2-trader sessions a day on each of two PCs
            # (2026-12-18). Otherwise send unclaimed, the re-send showing the login back.
            with self._within(RELEASE_SECONDS):
                job_claims.release(git, claim_id, self.host)
            if self.signed_out:
                return SIGNED_OUT
            self.unclaimed[claim_id] = LOGIN_UNCLAIMED
            return ""
        with self._within(job_claims.PUSH_SECONDS):
            attempt = job_claims.claim(git, claim_id, kind, self.host)
        if attempt.outcome == job_claims.LOST:
            return f"{CLAIMED_BY} {attempt.holder or 'another PC'}, which sent it"
        if attempt.outcome == job_claims.FAILED:
            self.unclaimed[claim_id] = attempt.said
        return self._groups(decision, claim_id)

    def _groups(self, decision: fix_plan.Decision, claim_id: str) -> str:
        """Why a peer's fixer holds a ledger group `decision` carries, or "".

        Each group is claimed across PCs (`fix_backlog.group_claim`): a session's claim
        at its own ledger is this machine's alone, and one defect filed on two PCs is one
        group on both, so d11693af was worked on two branches at once (5ca4d1d2). A send
        with any group lost is held whole and gives back what it took, since the next
        pass leaves that group out (`fix_backlog.peer_held`) and sends the rest.
        """
        ids = group_claims(decision)
        if not ids:
            return ""
        git = sweep.git_for(self.root / fix_cycle.DEVKIT)
        for group in ids:
            with self._within(job_claims.PUSH_SECONDS):
                attempt = job_claims.claim(git, group, job_claims.HARNESS, self.host)
            if attempt.outcome == job_claims.LOST:
                self.failed(decision)
                return f"{CLAIMED_BY} {attempt.holder or 'another PC'}, which sent it"
            if attempt.outcome == job_claims.FAILED:
                self.unclaimed.setdefault(claim_id, attempt.said)
        return ""

    def _heavy_hold(self, decision: fix_plan.Decision, claim_id: str) -> str:
        """Why a send that opens a session waits on this machine, or "": the disk floor,
        then a workstation's window for a worker (`job_claims.worker_first`). An update
        or a rerun opens no session, is one call, and waits for neither."""
        if decision.action in fix_plan.NO_SESSION:
            return ""
        if why := job_claims.disk_refusal(self.free_disk_mb):
            return why
        if on_this_machine(decision):
            return ""
        # The heartbeat read is a fetch, held to the pass's deadline like every other call.
        with self._within(job_claims.PUSH_SECONDS):
            return self.sightings.hold(self.role, claim_id, project=repo_of(decision))

    def note(self, decision: fix_plan.Decision) -> str:
        """What `decision`'s record line owes: that a workstation found no worker to
        leave it to, and that it went unclaimed, when either is so."""
        claim_id = claim_of(decision, self.host)[0]
        alone = self.sightings.notes.get(claim_id)
        said = self.unclaimed.get(claim_id)
        unclaimed = ""
        if said == LOGIN_UNCLAIMED:
            unclaimed = f" (unclaimed: {said})"
        elif said is not None:
            unclaimed = f" (claim failed open: {said[:120]})"
        return ("" if alone is None else f" ({alone})") + unclaimed

    def failed(self, decision: fix_plan.Decision) -> None:
        """Hand back the claim of a send that did not open: nothing is on it."""
        if self.writes:
            claim_id, _ = claim_of(decision, self.host)
            spare = min(max(self._left(), 0.0), RELEASE_SECONDS)
            stop = time.monotonic() + spare + GIVE_BACK_SECONDS
            git = _git_until(self.root / repo_of(decision), stop)
            job_claims.release(git, claim_id, self.host)
            devkit = _git_until(self.root / fix_cycle.DEVKIT, stop)
            for group in group_claims(decision):
                job_claims.release(devkit, group, self.host)
