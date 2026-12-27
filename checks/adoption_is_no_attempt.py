"""Measure for checks/adoption-is-no-attempt.toml: which real merges read as an attempt.

Asks the checkout's own `acceptance.adoption_only` about merges on d2-trader's default branch,
each against the commit before it. Reads git alone and changes nothing. Prints, for the
adoptions that changed nothing (`empty_adoptions`), #162's kind (`plain_adoptions`, held to
the one the incident named, since an adoption may also refresh a file the project owns) and
the merges that edited a check (`attempts`), how many there are and how many were misread.

The project is the neighbour of the main checkout, from any of its worktrees too.
Stdlib only: `acceptance.py` runs it with the machine's Python.
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

PROJECT = "d2-trader"
ADOPTION = "Adopt devkit "
# The merge #1375 was written for: d2-trader #162.
PLAIN = "7e0d2a3"


def git(checkout: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", *args], cwd=checkout, capture_output=True, text=True, timeout=60, check=False
    )
    if done.returncode:
        raise RuntimeError(f"git {args[0]} failed in {checkout}: {done.stderr.strip()}")
    return done.stdout


def neighbour(checkout: Path, name: str) -> Path:
    """The checkout of `name` beside the one that `checkout`'s worktrees hang off."""
    shared = git(checkout, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
    return Path(shared).parent.parent / name


def merges(project: Path) -> list[tuple[str, str, list[str]]]:
    """`(sha, subject, changed paths)` of each merge on origin's default branch, bar the root."""
    log = git(
        project, "log", "--first-parent", "-m", "--min-parents=1", "--name-only",
        "--no-renames", "--format=%x00%H%x01%s%x01", "origin/HEAD",
    )  # fmt: skip
    found = []
    for entry in log.split("\0")[1:]:
        sha, subject, paths = entry.split("\1")
        found.append((sha, subject, paths.split("\n")))
    return [(sha, subject, [p for p in paths if p]) for sha, subject, paths in found]


def judge(
    made: list[tuple[str, str, list[str]]], adoption_only: Callable[[str, str], bool]
) -> dict[str, int]:
    """The six counts, `adoption_only` being asked of each merge and the commit before it."""

    def ask(sha: str) -> bool:
        return adoption_only(f"{sha}^", sha)

    empty = [sha for sha, subject, paths in made if subject.startswith(ADOPTION) and not paths]
    plain = [sha for sha, _subject, _paths in made if sha.startswith(PLAIN)]
    attempts = [sha for sha, _s, paths in made if any(p.startswith("checks/") for p in paths)]
    return {
        "empty_adoptions": len(empty),
        "empty_adoptions_blamed": sum(not ask(sha) for sha in empty),
        "plain_adoptions": len(plain),
        "plain_adoptions_blamed": sum(not ask(sha) for sha in plain),
        "attempts": len(attempts),
        "attempts_missed": sum(ask(sha) for sha in attempts),
    }


def main(argv: list[str]) -> int:
    checkout = Path(argv[1]).resolve()
    project = neighbour(checkout, PROJECT)
    sys.path[:0] = [str(checkout / "scripts"), str(checkout / "scripts" / "hooks")]
    import acceptance

    counts = judge(merges(project), lambda a, b: acceptance.adoption_only(project, a, b))
    print("\n".join(f"{name} = {value}" for name, value in counts.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
