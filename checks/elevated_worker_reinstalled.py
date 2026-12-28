"""Measure for checks/elevated-worker-reinstalled-b9fc8vp.toml: does a PC's installed elevated
worker hold a given change?

    elevated_worker_reinstalled.py HOST COMMIT

The worker runs a copy in `C:\\ProgramData\\devkit\\elevated`, which no merge reaches. Reads that
copy's hash and its scheduled task on HOST over SSH, and compares the hash with every version
of `scripts/elevated_worker.py` this checkout's history holds. Changes nothing. Prints three
`name = value` lines:

- `worker_has_change`: 1 once the copy is the version COMMIT made, or a later one;
- `worker_can_run`: 1 while the copy is there and its task is neither missing nor disabled;
- `worker_unknown`: 1 where the copy is no version devkit ever had.

A PC that ssh cannot reach exits 255 with ssh's words, which `acceptance.py` reads to tell one
that is off. An answer that is not whole exits 1: it is no reading.

Run with the machine's Python, stdlib only. Tested in
`tests/test_check_elevated_worker_reinstalled.py`.
"""

from __future__ import annotations

import hashlib
import subprocess
import sys
from collections.abc import Collection
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from apps_stay_current import NO_WINDOW, Off, Unreadable, ask, sections

CHECKOUT = Path(__file__).resolve().parents[1]
SOURCE = "scripts/elevated_worker.py"

PROBE = r"""
$ProgressPreference = 'SilentlyContinue'
'== worker'
$copy = 'C:\ProgramData\devkit\elevated\elevated_worker.py'
if (Test-Path $copy) { (Get-FileHash $copy -Algorithm SHA256 -EA Stop).Hash } else { 'missing' }
'== task'
$task = Get-ScheduledTask -TaskName 'devkit-elevated' -EA 0
if ($task) { "$($task.State)" } else { 'missing' }
'== end'
"""


def git(*args: str) -> bytes:
    """What git prints in this checkout; `Unreadable` where it fails."""
    done = subprocess.run(
        ["git", *args], cwd=CHECKOUT, capture_output=True, creationflags=NO_WINDOW, check=False
    )
    if done.returncode:
        raise Unreadable(done.stderr.decode("utf-8", "replace").strip() or "git failed")
    return done.stdout


def hashes(source: bytes) -> set[str]:
    """The hashes one version may have on disk: git may check it out with either line ending."""
    unix = source.replace(b"\r\n", b"\n")
    return {hashlib.sha256(text).hexdigest() for text in (unix, unix.replace(b"\n", b"\r\n"))}


def versions(span: str) -> set[str]:
    """The hashes of every version of the worker the commits of `span` made."""
    commits = git("log", "--format=%H", span, "--", SOURCE).decode().split()
    return {found for commit in commits for found in hashes(git("show", f"{commit}:{SOURCE}"))}


def readings(text: str, wanted: Collection[str], known: Collection[str]) -> dict[str, int]:
    """The three numbers off what `PROBE` printed; `Unreadable` where a part said nothing."""
    said = sections(text)
    copy, task = said["worker"].strip().lower(), said["task"].strip().lower()
    if not copy or not task:
        raise Unreadable(f"the probe read the copy as {copy!r} and its task as {task!r}")
    there = copy != "missing"
    return {
        "worker_has_change": int(copy in wanted),
        "worker_can_run": int(there and task not in ("missing", "disabled")),
        "worker_unknown": int(there and copy not in known),
    }


def main(argv: list[str]) -> int:
    host, commit = argv
    try:
        wanted, known = versions(f"{commit}^..HEAD"), versions("HEAD")
        numbers = readings(ask(host, PROBE), wanted, known)
    except Off as off:
        print(off, file=sys.stderr)
        return 255
    except Unreadable as error:
        print(f"{host} could not be read: {error}", file=sys.stderr)
        return 1
    for name, value in numbers.items():
        print(f"{name} = {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
