"""Which person's steps the fix pass retires by itself once taken.

A group awaiting a person (`harness_triage.awaiting_person`) is shown with the command
that retires it -- `harness_triage.py --resolve-like <id>` -- on the dashboard and in
`workspace-status.py`. For most of them that command is noise: the pass checks the condition the
step asked for and writes the resolution itself (`fix_loop.retire_login`,
`retire_disk_freed`, `retire_cleared_paths`, ...), because the person who took the step
rarely comes back to write it. Telling them to anyway read as a chore an agent could
have done (2026-12-18), and it was: the pass already did.

`retires_itself` says which groups those are, so the readers drop the command for them
and keep it for the rest. It is a list kept beside the retirers, not derived from them:
`tests/test_self_retiring.py` holds each kind here to the constant its retirer files by,
so a renamed kind fails a test rather than putting the command back silently.

Tested in `tests/test_self_retiring.py`.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness_triage as triage
import tailnet_peers

# The fix-pass finding kinds a pass step retires once the condition clears, each beside
# the step that does: `fix_loop.LOGIN_KIND` (`retire_login`), `fix_loop.UNTRUSTED_KIND`
# (`retire_trusted`), `fix_loop.DISK_KIND` (`retire_disk_freed`),
# `fix_red.BILLING_KIND` (`billing`), `fix_elevated.KIND` (`fix_elevated.retire`).
# Spelled here because each of those modules imports what this one is imported by.
KINDS = frozenset(
    {
        "fixer-login-refused",
        "fixer-workspace-untrusted",
        "disk-held",
        "actions-billing-refused",
        "elevated-worker",
    }
)
FINDING = "fix-pass-finding"  # `fix_findings.FINDING`
FAILED_RUN_EVENT = "scheduled-job-failed"  # `fix_loop.FAILED_RUN_EVENT`

# What `log-wrap.failure_message` names an unattended job's row after: `retire_passed_jobs`
# retires the group once that job passes on the machine that filed every row of it.
UNATTENDED_FAILED = re.compile(r"""^unattended task (['"])(?P<title>.+)\1 failed$""")
# A step that deletes a tree an elevated process made (`reclaim.unreadable`, and the
# `pytest-root-unreadable` finding a fixer filed from it): `fix_loop.retire_cleared_paths`
# retires it once the tree is gone or this account can list it again.
CLEARED_PATH = re.compile(r'rmdir /s /q "(?P<path>[^"]+)"')


# Between a person's step and the command that retires its group. The dashboard cuts there,
# showing the step with the command beneath it.
RESOLVE_TAIL = " -- then: "


def owner_steps(items: list[triage.Item], here: str) -> list[str]:
    """Each step the open rows `items` await a person for (`triage.awaiting_person`), with
    the command that retires its group once taken. One owed on a PC other than `here` is
    led by that PC's name.

    A group a pass step retires by itself (`retires_itself`) carries no command: telling
    the person to write a resolution the pass writes is a chore that only looks like
    theirs."""
    awaiting = triage.awaiting_person(items, here)
    return [
        step
        if retires_itself(bucket)
        else f"{step}{RESOLVE_TAIL}python scripts/harness_triage.py --resolve-like "
        f"{bucket[0].id} --note '<the step taken>'"
        for _, bucket in triage.groups(items)
        if (step := awaiting.get(bucket[0].signature))
    ]


def kind_of(item: triage.Item) -> str:
    """A fix-pass finding's kind, the head of its `detail`; "" for any other row."""
    if item.event != FINDING:
        return ""
    return item.fields.get("detail", "").partition(": ")[0]


def retires_itself(bucket: list[triage.Item]) -> bool:
    """Whether a pass step retires this group, newest row first, once its step is taken.

    A failed job's group counts only when one machine filed every row:
    `retire_passed_jobs` reads that machine's own artifact, which cannot speak for a
    peer's runs, so a group spanning two PCs still needs the command."""
    if not bucket:
        return False
    newest = bucket[0]
    if kind_of(newest) in KINDS:
        return True
    step = triage.person_step(newest)
    if CLEARED_PATH.search(step) or tailnet_peers.named_down(step):
        return True
    return bool(UNATTENDED_FAILED.match(newest.fields.get("message", ""))) and all(
        item.event == FAILED_RUN_EVENT and item.host == newest.host for item in bucket
    )
