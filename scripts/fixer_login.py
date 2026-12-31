#!/usr/bin/env python3
"""Whether this machine's Claude Code login is refused, as the harness ledger has it.

Cut out of `fix_loop.py`, which files the row and retires it (`retire_login`), and keeps
the names its other callers read.

Tested in `tests/test_fixer_login.py`.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fix_findings
import fix_reports
import fixer_token
import harness_triage as triage

# Stable across every tree it hits, and naming the step no fixer can take, so its group
# awaits a person (`triage.awaiting_person`) instead of being sent a fixer that dies too;
# every re-send until then dies free (`fix_loop.mark_interrupted`).
LOGIN_KIND = "fixer-login-refused"
LOGIN_DETAIL = (
    "dispatched sessions end at their first reply, Claude Code's stored login refused "
    f"-- {triage.PERSON_STEP} run `claude auth login` on this machine"
)


def login_refused(history: list[triage.Item] | None, host: str) -> bool:
    """Whether `host` has an open `LOGIN_KIND` row in `history`, the ledger as
    `triage.load` reads it (None reads as empty): its dispatched sessions die at their
    first reply, so a send from it may not hold a claim another PC waits behind
    (`fix_claims.Turn.held`).

    `host` is always this PC, so a fixer token here answers no: its sessions run on that
    and not on the login the row is about, and no such row is filed while they do
    (`refused_again`)."""
    if fixer_token.usable():
        return False
    marker = f"{LOGIN_KIND}: "
    return any(
        item.fields.get("detail", "").startswith(marker) and item.host == host
        for item in triage.open_items(history or [], (fix_findings.FINDING,))
    )


def refused_again(tree: Path | None, writes: bool = True) -> str:
    """For a session in `tree` that ended on a refused login: what its re-send runs on
    instead (`fixer_token.after_refusal`), or "" when the owner has to sign in."""
    argv = fix_reports.launch_argv(tree) if tree else []
    return fixer_token.after_refusal(fixer_token.used(argv), writes)


def login_refused_here(devkit_dir: Path) -> bool:
    """`login_refused` of this machine, off the ledger in `devkit_dir`; `retire_login`
    clears it once a session reaches an outcome again. The host is the one the ledger
    stamps a row with (`harness_events.host_name`). **Every job that starts a session asks
    this before it claims, spends a round or counts an attempt**: the session dies at its
    first reply, and what it was charged to reads as the work's own failure."""
    return login_refused(triage.load(devkit_dir), triage.harness_events.host_name())
