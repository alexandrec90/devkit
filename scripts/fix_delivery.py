#!/usr/bin/env python3
"""Whether a fix made in devkit has reached the projects yet: merged is not delivered.

A project runs the vendored files of the devkit release it pinned, so devkit's fix for a
project's red changes nothing there until a tag carries it. The fix pass read the merge
as the end of the wait, and the resolution written before the merge as leave to start
over: a second fixer went at tvshell #177 four minutes after devkit #1264, the fix for
it, merged and before any release held it, and could only report the same wall
(71c34c35). So a project's problem is held, with no session:

- while the devkit PR its fixer named on a `Waits on:` line is `UNRELEASED` (`wait`);
- while the fix its resolved escalation names is open, merged but unreleased, or still in
  a devkit tree with no PR (`holds`). No fixer has to say so.

**Only a fix a release delivers waits for one.** A release is cut for what a project
receives and nothing else (`release-pipeline.deliverable_changes`), so a fix to devkit's
own code is over at its merge. **What cannot be read holds nothing**: a session that
finds nothing to do costs less than a hold nothing lifts.

Stdlib plus this repo's modules. Tested in `tests/test_fix_delivery.py`.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fix_budget
import fix_cycle
import fix_release
import fix_verify
import sweep

# No `fix_budget.SETTLED` state, so everything that reads one keeps waiting.
UNRELEASED = "MERGED, IN NO DEVKIT RELEASE YET"
# How a hold on a fix still in its tree opens, with the branch after it. It must not open
# with `fix_budget.WAITS_ON`, whose reader takes what follows for a URL.
UNOPENED = "waits for devkit branch "


@dataclass(frozen=True)
class Devkit:
    """devkit as a project's problem sees it: its PRs, and the tags of its checkout."""

    lookup: fix_verify.Lookup
    git: sweep.Git

    def wait(self, url: str, state: str) -> str:
        """`state`, or `UNRELEASED` where `url` is a merged devkit PR no release has."""
        repo, number = fix_verify.target(url)
        if state != fix_verify.LANDED or repo != fix_cycle.DEVKIT:
            return state
        return UNRELEASED if any(map(self._unreleased, self._prs(number) or [])) else state

    def holds(self, fixed_by: str, resolved_at: str) -> str:
        """Why the fix a resolution names (its `pr=`) is not in a release yet, or ""."""
        repo, what = fix_verify.target(fixed_by)
        if not what or repo not in ("", fix_cycle.DEVKIT):
            return ""
        prs = self._prs(what)
        if prs is None:
            return ""
        named = fix_verify.relevant(fix_verify.Resolution("", resolved_at, fixed_by, ""), prs)
        for pr in named:
            if pr.state == fix_verify.OPEN:
                return f"{fix_budget.WAITS_ON}{pr.url}: open"
            if self._unreleased(pr):
                return f"{fix_budget.WAITS_ON}{pr.url}: {UNRELEASED.lower()}"
        # A branch name alone may be any project's; devkit's worktrees share its refs.
        if not named and not repo and self._ok("rev-parse", "--verify", f"refs/heads/{what}"):
            return f"{UNOPENED}{what}, which holds the fix, to open its PR"
        return ""

    def _prs(self, what: str) -> list[fix_verify.Pr] | None:
        """devkit's PRs by number or head branch; None when GitHub gave no answer."""
        try:
            return self.lookup(fix_cycle.DEVKIT, what)
        except fix_verify.Unanswered:
            return None

    def _unreleased(self, pr: fix_verify.Pr) -> bool:
        """Whether `pr` merged something only a release delivers, and no tag has it.

        The tags are fetched before that is believed: a release cut on another PC, or by
        CI, is on origin first.
        """
        if pr.state != fix_verify.LANDED or not pr.commit or self._tagged(pr.commit):
            return False
        self.git("fetch", "--quiet", "--tags", "origin")
        if self._tagged(pr.commit):
            return False
        diff = self.git("diff", "--name-only", f"{pr.commit}^1", pr.commit)
        if diff.returncode != 0:
            return False
        pipeline = fix_release.release_pipeline
        changed = (diff.stdout or "").splitlines()
        return bool(pipeline.deliverable_changes(changed, pipeline.vendored_paths()))

    def _tagged(self, commit: str) -> bool:
        return bool((self.git("tag", "--contains", commit).stdout or "").strip())

    def _ok(self, *args: str) -> bool:
        return self.git(*args).returncode == 0


def at(
    root: Path,
    checkout: Path,
    gh_for: Callable[[Path], sweep.Git],
    git_for: Callable[[Path], sweep.Git],
) -> Devkit:
    """`Devkit` for the workspace at `root`, its tags read in `checkout`."""
    return Devkit(fix_verify.gh_lookup(root, [fix_cycle.DEVKIT], gh_for), git_for(checkout))
