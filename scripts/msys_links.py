#!/usr/bin/env python3
"""The parent links Git Bash keeps and Windows does not, for `reap_machine`'s ancestry.

MSYS has no `exec` on Windows: it starts a new process and lets the old one exit, so
whatever Git Bash `exec`s has a dead Windows parent from its first moment. On 2026-12-24
that made a live run an orphan. A session's `timeout 600 python scripts/run-tests.py`
ran under a bash still alive under a live `claude`, but `timeout`'s Windows parent was
the forked bash it had replaced; the reap pass read "no living owner above it" and ended
the pytest under it, and the session saw a run that failed with no summary (451d7a56).

MSYS keeps the real tree itself, and its `ps` prints it with each process's Windows pid.
`read` turns that into `Links`: the live ancestors of each Windows pid, nearest first. A
genuine orphan stays one, since a shell whose session has gone has MSYS parent 1.

**Unknown is busy**: `ps` failing is `None` with a reason, never "no links", so the
caller can keep what it could not judge. No Git for Windows at all is `{}`: nothing on
that machine was started through it.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rc_machine

PS_TIMEOUT = 60

# `ps -el`: an optional state letter, then PID, PPID, PGID and WINPID. What follows (tty,
# uid, a start time that may be two words, the command) is not needed.
_ROW = re.compile(r"^[A-Z]?\s*(\d+)\s+(\d+)\s+\d+\s+(\d+)\s")

# A Windows pid to the Windows pids above it, nearest first.
Links = dict[int, tuple[int, ...]]
Runner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]


def run_ps(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(argv),
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=PS_TIMEOUT,
        creationflags=rc_machine.NO_WINDOW,
    )


def find_ps(git: str | None) -> Path | None:
    """The `ps.exe` of the Git for Windows that `git` belongs to, wherever in it `git` is."""
    if not git:
        return None
    for parent in Path(git).parents:
        candidate = parent / "usr" / "bin" / "ps.exe"
        if candidate.is_file():
            return candidate
    return None


def parse(text: str) -> Links:
    """`ps -el` output as `Links`.

    The whole chain rather than the parent alone: a parent that `exec`s between the
    Windows table being read and this one is listed under a pid that table lacks, and
    the ancestor above it still answers who owns the row.
    """
    rows = {}
    for line in text.splitlines():
        if match := _ROW.match(line):
            pid, ppid, winpid = (int(group) for group in match.groups())
            rows[pid] = (ppid, winpid)
    links: Links = {}
    for pid, (ppid, winpid) in rows.items():
        above: list[int] = []
        seen = {pid}
        while ppid in rows and ppid not in seen:
            seen.add(ppid)
            ppid, parent = rows[ppid]
            above.append(parent)
        links[winpid] = tuple(above)
    return links


def read(
    run: Runner = run_ps, git: str | None = None, windows: bool = os.name == "nt"
) -> tuple[Links | None, str]:
    """`(links, "")`, or `(None, why)` when Git Bash is here and its `ps` did not answer."""
    if not windows:
        return {}, ""
    ps = find_ps(git or shutil.which("git"))
    if ps is None:
        return {}, ""
    try:
        result = run([str(ps), "-el"])
    except subprocess.TimeoutExpired:
        return None, f"its `ps` did not answer within {PS_TIMEOUT} s"
    except (OSError, subprocess.SubprocessError) as error:
        return None, f"its `ps` could not run: {error}"
    if result.returncode != 0:
        return None, f"its `ps` exited {result.returncode}"
    # `ps` is itself an MSYS process, so a list it really read is never empty.
    links = parse(result.stdout or "")
    return (links, "") if links else (None, "its `ps` listed no process")
