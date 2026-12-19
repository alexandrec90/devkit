#!/usr/bin/env python3
"""What the fix pass does about the elevated worker: says what is true, and prompts for nothing.

**The harness does not ask for an install or an upgrade.** The installer and the
interpreter it copies are read from folders the user can write, so running it trusts the
machine at that moment. An unreviewed merge plus a prompted admin paste is the dispatcher
this design refused. So a copy behind the checkout files nothing at all, and `--check` is
where that is read: a worker that is installed keeps working.

**One person's step, and only while it is true:** a real request waiting on a machine with
no worker, or with one whose installed copy predates the verb asked for
(`elevated_request.read_waiting`, `elevated_request.knows`), or a run that failed on such
a copy, each a need rather than a state. It names the machine and the exact command, and
goes when the request ages out, the run passes or a current worker appears.

Two more are filed for a fixer rather than a person, since neither wants an admin paste:
- a run a current worker reports `failed` or `refused`, bar a refusal inside the verb's
  rate limit, which is the limit working (`rate_limited`): it cannot write the ledger, and
  its exit code does not outlast the next fire, so `elevated_request.results` is how those
  reach anyone. On an outdated copy it is the reinstall step instead: a fixer's change
  reaches that copy only through a reinstall;
- a task or folder the user can reach (`EXPOSED`), which is a defect however it happened.

**One row per machine, and a machine retires only its own.** `host=` is deliberately not
part of a ledger signature, so the machine's name goes in the detail. The ledger can be
pooled, so a row this pass did not cause is about another PC, which only that PC can check.

Tested in `tests/test_fix_elevated.py`.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import elevated_request
import fix_findings
import fix_loop

KIND = "elevated-worker"


def step(host: str, checkout: Path) -> str:
    """The step, naming the machine. A fixer's, not the owner's
    (`harness_triage.PERSON_ONLY`): `ssh <host>` is an administrator's login on every PC."""
    return (
        f"on {host}, run `{elevated_request.install_command(checkout)}` as an administrator: "
        f"`ssh {host}` logs in as one, and on this PC ssh in through a peer"
    )


def waiting_detail(host: str, checkout: Path, verb: str, outdated: bool = False) -> str:
    """The finding's line, stable across passes: no count, no date."""
    lacks = "whose elevated worker predates it" if outdated else "which has no elevated worker"
    return (
        f"{verb} was requested on {host}, {lacks} "
        f"-- {fix_findings.triage.PERSON_STEP} {step(host, checkout)}"
    )


def owed(
    host: str,
    checkout: Path,
    answer: tuple[str, str],
    waiting: list[str],
    outcomes: dict[str, tuple[str, str]],
    predating: list[str] | None = None,
) -> list[str]:
    """Every detail true of this machine now."""
    state, why = answer
    details = [waiting_detail(host, checkout, verb) for verb in waiting]
    details += [waiting_detail(host, checkout, verb, outdated=True) for verb in predating or []]
    if state == elevated_request.EXPOSED:
        details.append(f"the elevated worker on {host} is exposed: {why}")
    # A run that failed on a copy older than the checkout is the person's step: whatever a
    # fixer changes reaches that PC only through a reinstall, so a fixer sent at it can
    # only fix the checkout again (2026-12-11: Docker's upgrade timing out at 600 s, fixed
    # here, still failed every idle night on the copy installed 2026-11-30).
    stale = (
        f", on a worker that predates scripts/{elevated_request.WORKER_NAME}"
        f" -- {fix_findings.triage.PERSON_STEP} {step(host, checkout)}"
        if state == elevated_request.OUTDATED
        else ""
    )
    details += [
        f"{subject} on {host} {result}: {detail}{stale}"
        for subject, (result, detail) in sorted(outcomes.items())
        if result == elevated_request.FAILED
        or (result == elevated_request.REFUSED and not rate_limited(detail))
    ]
    return details


# How the worker words a request dropped inside its verb's window
# (`elevated_worker.serve`, `elevated_worker.window`): `<why>, inside its 12-hour rate
# limit`. The installed copy writes it, so it is matched as written, not imported.
RATE_LIMITED = re.compile(r", inside its \d+-(?:hour|minute) rate limit$")


def rate_limited(detail: str) -> bool:
    """Whether a refusal is the rate limit working: the verb ran inside its window, so
    the worker dropped the request, as it says a caller that still needs it asks again.
    No fixer can act on that. 2026-12-19: a reinstall ran `upgrade-machine-apps` at
    06:00Z, the nightly request four hours later was refused, and the refusal was filed
    and sent at (94f0e3d6). Every other refusal -- a spool that cannot be trusted, a
    request or a window that cannot be written -- is still a defect."""
    return bool(RATE_LIMITED.search(detail))


def check(
    ctx: fix_loop.Context,
    journal: fix_findings.Journal,
    ask: Callable[[Path], tuple[str, str]] = elevated_request.state,
    outcomes: Callable[[], dict[str, tuple[str, str]]] = elevated_request.results,
) -> list[str]:
    """File what is true of this PC, retire what no longer is: lines for the record. Off
    Windows there is no worker, so nothing happens at all."""
    if not elevated_request.WINDOWS:
        return []
    machine = fix_findings.triage.harness_events.host_name()
    answer = ask(ctx.devkit_dir)
    if answer[0] == elevated_request.UNKNOWN:
        return []
    missing = answer[0] == elevated_request.MISSING
    waiting = elevated_request.read_waiting(ctx.devkit_dir, ctx.now.timestamp()) if missing else []
    if not missing and ctx.writes:
        elevated_request.clear_waiting(ctx.devkit_dir)
    # An outdated copy asks for nothing by itself: only a request it cannot serve, which
    # `elevated_request.knows` noted apart from the no-worker ones, is a need.
    outdated = answer[0] == elevated_request.OUTDATED
    predating = (
        elevated_request.read_waiting(
            ctx.devkit_dir, ctx.now.timestamp(), elevated_request.PREDATES
        )
        if outdated
        else []
    )
    if answer[0] == elevated_request.CURRENT and ctx.writes:
        elevated_request.clear_waiting(ctx.devkit_dir, elevated_request.PREDATES)
    details = owed(machine, ctx.devkit_dir, answer, waiting, outcomes(), predating)
    journal.add(*(fix_findings.Finding(KIND, fix_loop.fix_cycle.DEVKIT, line) for line in details))
    filed = [f"{machine} -- filed: {line.split(' -- ')[0]}" for line in details]
    return filed + retire(ctx, machine, {f"{KIND}: {line}" for line in details})


def retire(ctx: fix_loop.Context, machine: str, keep: set[str], kind: str = KIND) -> list[str]:
    """Resolve this machine's open `kind` rows other than `keep`, the ones true now."""
    marker = f"{kind}: "
    triage = fix_findings.triage
    stale = [
        item
        for item in triage.open_items(triage.load(ctx.devkit_dir), (fix_findings.FINDING,))
        if item.fields.get("detail", "").startswith(marker)
        and item.host == machine
        and item.fields["detail"] not in keep
    ]
    note = "no longer true of this PC, as of this pass"
    if stale and ctx.writes:
        triage.resolve([item.id for item in stale], note, root=ctx.devkit_dir)
    verb = "retired" if ctx.writes else "would retire"
    return [f"{verb} [{item.id}] -- {note}" for item in stale]
