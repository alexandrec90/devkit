"""Measure for checks/timed-out-send-frees-claim.toml: does a send the clock ended free its claim.

Runs the checkout's own `fix_send.send_all` on one made-up red of devkit's, claimed for real
on devkit's origin under an id no pass uses, with a dispatch that only waits. The step's stop
is `DEADLINE` seconds in, so the clock ends it. The projects root is the checkout's parent, or
the second argument, for trying a worktree's code. Prints three `name = value` lines:

- `claims_taken`: claims the send won on origin (0 when GitHub could not be reached);
- `sends_ended_by_clock`: sends held for time once started;
- `claims_left_held`: claims origin still holds afterwards, which this then removes.

No tree is cut, no session started and no ledger of the machine's written. Stdlib only:
`acceptance.py` runs it with the machine's Python.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import io
import sys
import tempfile
import time
from pathlib import Path

# The send's deadline, and how far past it the step's calls may run here.
DEADLINE = 15.0
GRACE = 2.0


def report(taken: int, ended: int, left_held: int) -> str:
    return f"claims_taken = {taken}\nsends_ended_by_clock = {ended}\nclaims_left_held = {left_held}"


def probe(checkout: Path, projects: Path) -> tuple[int, int, int]:
    sys.path[:0] = [str(checkout / "scripts"), str(checkout / "scripts" / "hooks")]
    import agent_models
    import fix_claims
    import fix_findings
    import fix_loop
    import fix_plan
    import fix_send
    import ship_intent
    import sweep

    host = fix_claims.host_name()
    claims = fix_claims.job_claims
    won: list[str] = []
    real_claim = claims.claim

    def claim(git, claim_id, *args, **kwargs):
        attempt = real_claim(git, claim_id, *args, **kwargs)
        if attempt.outcome == claims.WON:
            won.append(claim_id)
        return attempt

    def stalled(decision, root, launch, problem: str = "") -> int:
        hang = [sys.executable, "-c", "import time; time.sleep(120)"]
        return ship_intent.run_quiet(hang, check=False).returncode

    def unread(path: Path) -> int | None:
        return None

    def still_red(decision, root) -> str:
        return ""

    claims.claim = claim
    # What this machine has free, or its turn among the PCs, is not what is measured.
    claims.wait_turn = lambda *_args, **_kwargs: 0.0
    claims.free_disk_mb = unread
    fix_send.host_memory.available_mb = lambda: None
    fix_send.dispatch = stalled
    # The made-up red has no run on record: read off this machine's last health run, which
    # is another red's, it was "passed since the plan" and never sent after each green one.
    fix_send.passed_since = still_red
    fix_send.SEND_GRACE_SECONDS = GRACE

    red = fix_plan.Failure(
        fix_plan.LOCAL,
        "devkit",
        0,
        "acceptance probe",
        "",
        base="main",
        sha=f"timed-out-send-probe-{host}",
        workflow=fix_plan.RUNTIME_HEALTH,
        signature=("timed-out-send-probe",),
    )
    decision = fix_plan.Decision(fix_plan.DISPATCH, "acceptance probe", (red,))
    with tempfile.TemporaryDirectory(prefix="timed-out-send-") as name:
        folder = Path(name)
        now = dt.datetime.now(dt.UTC)
        ctx = fix_loop.Context(
            projects,
            ["devkit"],
            folder,
            folder / "ledger.json",
            folder / "history.jsonl",
            fix_send.fix_cycle.DISPATCH,
            now,
        )
        deadline = time.monotonic() + DEADLINE
        journal = fix_findings.Journal(folder, left=lambda: deadline - time.monotonic())
        launch = agent_models.Launch("claude-bg")
        # A harness session's own claims are another send's to give back, not this one's.
        closed = fix_loop.Closed(harness_busy="the acceptance probe")
        _sent, held, _code = fix_send.send_all([decision], ctx, launch, journal, closed)
    ended = sum(why.startswith(fix_send.HELD_FOR_TIME) for _decision, why in held)
    git = sweep.git_for(checkout)
    left = [claim_id for claim_id in won if claims.on_server(git, claims.claim_ref(claim_id)) != ""]
    for claim_id in left:
        claims.release(git, claim_id, host)
    return len(won), ended, len(left)


def main(argv: list[str]) -> int:
    said = io.StringIO()
    with contextlib.redirect_stdout(said):
        checkout = Path(argv[1]).resolve()
        found = probe(checkout, Path(argv[2]) if len(argv) > 2 else checkout.parent)
    print(said.getvalue(), end="", file=sys.stderr)
    print(report(*found))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
