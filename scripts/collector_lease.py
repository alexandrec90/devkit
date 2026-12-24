#!/usr/bin/env python3
"""Which one of the machines assigned a `failover` collector may run it right now.

Every machine set to `run` one asks on every pass for its claim (`job_claims`: a ref only
one PC can create), and one that loses acts as if set to `stop` until it wins. The holder
renews every pass, so a machine that is off or asleep stops renewing and another takes
the collector over once the claim has stood `job_claims.TTL`. The assignment file is never
changed: a machine's own answer is still `run`, and `RECORD` says what that came to.

**A machine that cannot reach GitHub stops before anyone else may start.** It goes on for
`GRACE` after its last renewal and not past it, which is shorter than the TTL by more than
one pass. That holds for a machine whose passes run; an engine that restarts a container
by itself at boot (`restart: unless-stopped`) may run it until the first pass.

**No data moves.** A `failover` collector is one whose copies merge afterwards.

**Every other collector's machine claims it too, to be seen and nothing more** (`vouch`).
Each PC's assignment is its own file, so when the one running ibkr_trader was reinstalled
in December 2026 no other could tell, and it ran nowhere for days unreported (a1f46c2f).
A claim left to go stale says that to every PC (`fix_tripwires.idle_collectors`); one
given back by `stop-here` or `release` says the collector is off by choice.
"""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collectors_config as config
import host_memory
import job_claims
import sweep

# Machine-local, beside the assignment: `{project: {held, holder, at}}`.
RECORD = Path("logs/collectors.claims.json")
HELD, HOLDER, AT = "held", "holder", "at"

# Seconds a holder keeps running on a claim it can no longer renew.
GRACE = 40 * 60

# The same, for the claims of `vouch`, and how old one gets before it is renewed.
VOUCHED = Path("logs/collectors.vouched.json")
VOUCH_EVERY = 40 * 60

# The longest one claim takes: its turn, a push, the read of who holds it, a second push.
BOUND = job_claims.MAX_DELAY_SECONDS + 2 * job_claims.PUSH_SECONDS + sweep.NETWORK_TIMEOUT


@dataclass(frozen=True)
class Claimant:
    """The machine asking for a claim, and what it asks through."""

    git: job_claims.Git
    host: str
    say: Callable[[str], None]
    now: Callable[[], float] = time.time
    free_mb: Callable[[], int | None] = host_memory.available_mb
    sleep: Callable[[float], None] = time.sleep


def claim_id(project: str) -> str:
    return f"{job_claims.COLLECTOR_CLAIM}{project}"


def load(path: Path) -> dict[str, dict]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {str(k): v for k, v in raw.items() if isinstance(v, dict)}


def save(path: Path, record: Mapping[str, dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def effective(
    collectors: Sequence[config.Collector],
    assignment: Mapping[str, str],
    record: Mapping[str, dict],
) -> dict[str, str]:
    """`assignment` as the last pass acted on it: `stop` where the claim was not held."""
    acted = dict(assignment)
    for c in collectors:
        known = record.get(c.project)
        if c.failover and acted.get(c.project) == config.RUN and known and not known.get(HELD):
            acted[c.project] = config.STOP
    return acted


def standing(project: str, record: Mapping[str, dict]) -> str:
    """What the last pass learned of `project`'s claim, for `status`: "" before any. A
    machine standing by is still assigned `run`, so without this its line read as a
    collector that died."""
    known = record.get(project)
    if not known:
        return ""
    if known.get(HELD):
        return "this machine holds the claim"
    holder = known.get(HOLDER)
    return f"{holder} runs it -- standing by here" if holder else "no claim could be made"


def runs_here(
    collector: config.Collector, assignment: Mapping[str, str], record: Mapping[str, dict]
) -> bool:
    """Whether this machine is the one writing `collector`'s data: set to `run` it and, for
    a `failover` one, holding its claim. Stricter than `effective`, which goes by what the
    last pass did: with no record yet, a machine set to `run` one has claimed nothing."""
    if assignment.get(collector.project) != config.RUN:
        return False
    return not collector.failover or bool(record.get(collector.project, {}).get(HELD))


def runner_elsewhere(
    project: str, record: Mapping[str, dict], git: job_claims.Git, host: str, now: float
) -> str:
    """The other machine holding `project`'s claim, or "". Origin's answer where it has
    one, else what the last pass here learned."""
    held = job_claims.holder(git, job_claims.claim_ref(claim_id(project)))
    if held is not None:
        live = not job_claims.expired(held, job_claims.COLLECTOR, now)
        return held.host if live and held.host != host else ""
    known = record.get(project, {})
    return "" if known.get(HELD) else str(known.get(HOLDER) or "")


def resolve(
    collectors: Sequence[config.Collector],
    assignment: Mapping[str, str],
    path: Path,
    here: Claimant,
) -> dict[str, str]:
    """Claim, renew or give back each `failover` collector's claim; the assignment to act
    on. Touches nothing, and asks nothing, where none is declared."""
    record = load(path)
    acted = dict(assignment)
    changed = False
    for collector in collectors:
        if not collector.failover:
            continue
        name = collector.project
        known = record.get(name, {})
        if assignment.get(name) == config.RUN:
            if not _hold(name, known, record, here):
                acted[name] = config.STOP
            changed = True
        elif known and _let_go(name, known, here):
            record.pop(name)
            changed = True
    if changed:
        save(path, record)
    return acted


def vouch(
    collectors: Sequence[config.Collector],
    assignment: Mapping[str, str],
    path: Path,
    here: Claimant,
) -> None:
    """Claim, on origin, each collector without `failover` this machine is set to `run`,
    and give the claim back once it no longer is. It decides nothing: one machine is
    assigned each of these, and it runs whatever this comes to."""
    record = load(path)
    changed = False
    for collector in collectors:
        if collector.failover:
            continue
        name = collector.project
        known = record.get(name, {})
        if assignment.get(name) != config.RUN:
            if known and _let_go(name, known, here):
                record.pop(name)
                changed = True
            continue
        moment = here.now()
        if known and 0 <= moment - float(known.get(AT, 0)) < VOUCH_EVERY:
            continue
        got = job_claims.claim(here.git, claim_id(name), job_claims.COLLECTOR, here.host, moment)
        if got.won:
            record[name] = {HELD: True, HOLDER: here.host, AT: moment}
            changed = True
        elif known or got.outcome == job_claims.LOST:
            why = f"{got.holder} still claims it" if got.holder else got.said or got.outcome
            here.say(f"{name}: could not say on origin that it runs here ({why})")
    if changed:
        save(path, record)


def _let_go(name: str, known: Mapping, here: Claimant) -> bool:
    """Give the claim back; whether its record is done with. One that could not be given
    back is kept, so the next pass retries, until it is old enough for anyone to break."""
    moment = here.now()
    if not known.get(HELD) or job_claims.release(here.git, claim_id(name), here.host):
        return True
    ttl = job_claims.ttl_of(job_claims.COLLECTOR).total_seconds()
    return moment - float(known.get(AT, 0)) >= ttl


def _hold(name: str, known: Mapping, record: dict[str, dict], here: Claimant) -> bool:
    """Whether this machine may run `name` for this pass; what it learned, in `record`."""
    mine = bool(known.get(HELD))
    if not mine:
        # A short machine only goes last: refused, it would run nowhere with no other PC on.
        job_claims.wait_turn(here.free_mb(), here.sleep)
    # Read before the push: the claim's commit carries this moment, so a slow push must
    # not make this machine believe it renewed later than the ref says.
    moment = here.now()
    got = job_claims.claim(here.git, claim_id(name), job_claims.COLLECTOR, here.host, moment)
    if got.won:
        record[name] = {HELD: True, HOLDER: here.host, AT: moment}
        if got.broke:
            here.say(f"{name}: taken over from {got.broke}, which stopped renewing")
        elif not mine:
            here.say(f"{name}: claimed by this machine")
        return True
    if got.outcome == job_claims.LOST:
        record[name] = {HELD: False, HOLDER: got.holder, AT: moment}
        here.say(f"{name}: {got.holder or 'another machine'} runs it -- standing by here")
        return False
    if mine and 0 <= moment - float(known.get(AT, 0)) < GRACE:
        here.say(f"{name}: could not renew the claim ({got.said}) -- still inside its grace")
        return True
    record[name] = {HELD: False, HOLDER: "", AT: moment}
    here.say(f"{name}: no claim could be made ({got.said}) -- not run here")
    return False
