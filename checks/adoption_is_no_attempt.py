"""Measure for checks/adoption-is-no-attempt.toml: what follows a failed check and a merge.

Replays real merges through the checkout's own `acceptance.tend`, the function every health
run moves a check on with. For each merge, one of the project's own checks is failed at the
commit before it: a checker is started, its numbers miss, and the red goes to the fixer. Then
the health run after the merge is played, and two things are read off it: whether a second
checker was started, and whether the red still names the check, which is what the fix pass
sends a fixer at. Only the ends that leave the process are replaced: the checker's session,
the notice, the check's own commands (which answer nothing, so the check stays failed) and
the folder its state is kept in. git is the real one, and nothing in any project changes.

The merges are all of d2-trader's, where the incident was, and the newest `RECENT` adoptions
of every other project that holds checks. An adoption says in its subject how many files it
wrote, so one that changed more carries somebody's work and is only counted, as
`adoptions_with_other_work`. No list of file names decides it: an adoption also refreshes
files the project owns, and leaving those out hid that each one read as an attempt.

The projects are the neighbours of the main checkout, from any of its worktrees too.
Stdlib only: `acceptance.py` runs it with the machine's Python.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NamedTuple

PROJECT = "d2-trader"
ADOPTION = "Adopt devkit "
WROTE = re.compile(r"^Adopt devkit \S+ \((\d+) vendored file\(s\)\)")
RECENT = 5
# Merges replayed at once: a few git processes, on a PC that may be in use.
AT_ONCE = 4


class Merge(NamedTuple):
    sha: str
    subject: str
    paths: list[str]


class After(NamedTuple):
    """What the health run after a merge did about a check that had failed before it."""

    second_checker: bool
    fixer_sent: bool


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


def merges(project: Path) -> list[Merge]:
    """Each merge on origin's default branch, newest first, bar the root."""
    log = git(
        project, "log", "--first-parent", "-m", "--min-parents=1", "--name-only",
        "--no-renames", "--format=%x00%H%x01%s%x01", "origin/HEAD",
    )  # fmt: skip
    found = []
    for entry in log.split("\0")[1:]:
        sha, subject, paths = entry.split("\1")
        found.append(Merge(sha, subject, [path for path in paths.split("\n") if path]))
    return found


def kind(merge: Merge) -> str:
    """`empty` or `plain` for an adoption alone, `mixed` for one that carries other work,
    `attempt` for a merge that edited a check, "" for any other."""
    if merge.subject.startswith(ADOPTION):
        if not merge.paths:
            return "empty"
        wrote = WROTE.match(merge.subject)
        return "plain" if wrote and len(merge.paths) <= int(wrote[1]) else "mixed"
    return "attempt" if any(path.startswith("checks/") for path in merge.paths) else ""


def others(checkout: Path) -> list[Path]:
    """Every other project beside the main checkout that holds checks and adopts devkit."""
    found = []
    for project in sorted(neighbour(checkout, PROJECT).parent.iterdir()):
        if project.name == PROJECT or not (project / ".git").is_dir():
            continue
        with contextlib.suppress(RuntimeError):
            git(project, "cat-file", "-e", "origin/HEAD:checks")
            git(project, "cat-file", "-e", "origin/HEAD:DEVKIT_FILES.json")
            found.append(project)
    return found


def replay(project: Path, before: str, sha: str) -> After:
    """A check of `project` failed at `before`, then the health run once `sha` had merged."""
    import acceptance
    import e2e_results
    import sweep

    real = acceptance.checks_at(sweep.git_for(project), "origin/HEAD")
    check = next(found for found in real if not found.problems)
    launched: list[str] = []
    noon = dt.datetime(2026, 12, 27, 12)

    def launch(_cwd: Path, name: str, _prompt: str) -> str:
        launched.append(name)
        return ""

    with tempfile.TemporaryDirectory(prefix="adoption-replay-") as folder:
        seams = acceptance.Seams(
            root=Path(folder),
            runner=lambda command, *_a, **_k: subprocess.CompletedProcess(command, 0, "", ""),
            launch=launch,
            stop=lambda _session: [],
            notify=lambda *_a, **_k: None,
            now=lambda: noon,
            login_refused=lambda _root: False,
            behind=lambda _checkout, _tip: "",
        )

        def health_run(tip: str) -> tuple[str, list[str]]:
            _any, lines = acceptance.tend_checks(project.name, project, [check], tip, seams)
            return acceptance.load_state(project.name, check.id, seams.root).status, lines

        health_run(before)
        stamp = acceptance.now_stamp(noon)
        missed = acceptance.judge(check, {}, at=stamp)
        acceptance.record_measured(project.name, check.id, missed, seams.root)
        verdict = acceptance.Verdict(True, "it measures the request", stamp)
        acceptance.record_verdict(project.name, check.id, verdict, seams.root)
        status, _lines = health_run(before)
        if status != acceptance.FAILED or len(launched) != 1:
            raise RuntimeError(f"{project.name}: the first fail was not replayed: {status}")
        _status, lines = health_run(sha)
    red = e2e_results.signature_of("\n".join(lines), 1, project.name, e2e_results.HEALTH)
    return After(len(launched) > 1, acceptance.finding_id(project.name, check.id) in red)


def tally(judged: Iterable[tuple[str, After | None]]) -> dict[str, int]:
    """The counts, of `(kind, what followed)` for each merge; a `mixed` one is not replayed."""
    seen = list(judged)

    def count(wanted: str, told: Callable[[After], bool] = lambda _after: True) -> int:
        return sum(name == wanted and after is not None and told(after) for name, after in seen)

    return {
        "empty_adoptions": count("empty"),
        "empty_adoptions_blamed": count("empty", lambda after: after.second_checker),
        "plain_adoptions": count("plain"),
        "plain_adoptions_blamed": count("plain", lambda after: after.second_checker),
        "adoptions_with_no_fixer": sum(
            count(name, lambda after: not after.fixer_sent) for name in ("empty", "plain")
        ),
        "attempts": count("attempt"),
        "attempts_missed": count("attempt", lambda after: not after.second_checker),
        "adoptions_with_other_work": sum(name == "mixed" for name, _after in seen),
    }


def worth(project: Path, recent: int | None = None) -> list[tuple[Path, str, Merge]]:
    """`(project, kind, merge)` of each merge that has a kind, or with `recent` of that many
    of the newest adoptions alone."""
    made = [(project, name, merge) for merge in merges(project) if (name := kind(merge))]
    if recent is None:
        return made
    return [job for job in made if job[1] in ("empty", "plain")][:recent]


def followed(job: tuple[Path, str, Merge]) -> tuple[str, After | None]:
    """The job's kind and what followed its merge, a misread one named on stderr."""
    project, name, merge = job
    if name == "mixed":
        return name, None
    after = replay(project, f"{merge.sha}^", merge.sha)
    if after.second_checker == (name != "attempt"):
        print(f"misread: {project.name} {merge.sha[:9]} {merge.subject}", file=sys.stderr)
    return name, after


def main(argv: list[str]) -> int:
    checkout = Path(argv[1]).resolve()
    sys.path[:0] = [str(checkout / "scripts"), str(checkout / "scripts" / "hooks")]
    import acceptance  # noqa: F401 - loaded once here, before the threads that share it

    jobs = worth(neighbour(checkout, PROJECT))
    for project in others(checkout):
        jobs += worth(project, RECENT)
    # What `acceptance` says of each replayed run is not a reading of this check.
    with contextlib.redirect_stdout(sys.stderr), ThreadPoolExecutor(AT_ONCE) as pool:
        judged = list(pool.map(followed, jobs))
    print(f"projects = {len({project for project, _name, _merge in jobs})}")
    print("\n".join(f"{name} = {value}" for name, value in tally(judged).items()))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
