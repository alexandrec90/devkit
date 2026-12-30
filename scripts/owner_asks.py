"""A step only the owner can take, said so that they can take it: what, why, and how.

A ledger row words its step for whoever files it ("run `claude auth login` on this machine"),
and the dashboard showed that as it stood: which machine, and what it is for, was the
reader's to know. `ask` turns one into three plain sentences for the Needs you tab. The
steps are `harness_triage.PERSON_ONLY`'s, and `tests/test_owner_asks.py` fails when one of
those kinds has no wording here.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

# `(what the step says, what it is, why it matters)`, the first match winning.
ASKS = (
    (
        re.compile(r"\bclaude auth login\b"),
        "Sign in to Claude",
        "Until then that PC cannot start Claude, so it fixes nothing that breaks.",
    ),
    (
        re.compile(r"\bauth login\b"),
        "Sign in to an account",
        "The sign-in opens a browser and asks for your own account.",
    ),
    (
        re.compile(r"\bcaptcha\b", re.IGNORECASE),
        "Sign in to a website that wants to see a person",
        "The site has locked your account or asks for a code only you get. Nothing is "
        "collected from it until then.",
    ),
    (
        re.compile(r"\bpower on\b"),
        "Turn a PC on",
        "It is off, and nothing can switch it on from another PC.",
    ),
    (
        re.compile(r"\bActions billing\b"),
        "Settle the GitHub bill",
        "GitHub runs no tests for your projects until then.",
    ),
    (
        re.compile(r"\bmake \S+ public\b"),
        "Decide whether to make a project public",
        "Anyone could then read its code, and that cannot be taken back.",
    ),
)


def _names(hosts: Sequence[str]) -> str:
    return " and ".join([", ".join(hosts[:-1]), hosts[-1]] if len(hosts) > 1 else hosts)


def ask(step: str, hosts: Sequence[str] = ()) -> dict[str, str]:
    """`{"title", "why", "how"}` for `step`, owed on `hosts`. A step of no known kind is
    shown in its own words, never dropped."""
    where = _names(hosts)
    how = step.replace("on this machine", f"on {where}") if where else step
    how = how[:1].upper() + how[1:]
    for pattern, title, why in ASKS:
        if pattern.search(step):
            return {"title": f"{title} on {where}" if where else title, "why": why, "how": how}
    return {"title": "A step only you can take", "why": "", "how": how}
