#!/usr/bin/env python3
"""The whole suite in parts, and a stopped run that goes on from the part it reached.

Claude Code stops a session's background task when the PC runs low on memory. The suite
was one pytest of about twenty-five minutes that recorded nothing until it ended, so a
stop at minute eight lost all of it, and the session finished by hand in five `--only`
runs (4b4b6476). `run-tests.py --all` now runs `parts` one after another, sizing the
workers afresh for each from the memory free then, and `run` records each part as it
ends: the same command given again skips the parts that finished.

What finished counts only for the same code under the same interpreter (`tree_key`), and
the record is deleted once a run reaches its end, so a completed run, red or green, is
never replayed. Not vendored; `run-tests.py` carries on without this file.

Tested in `tests/test_suite_parts.py`.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

# Enough that a stop loses a few minutes, few enough that starting pytest and its
# workers again for each stays a small share of the run.
PARTS = 8


def parts(root: Path, tests: str = "tests", count: int = PARTS) -> list[list[str]]:
    """Every test file under `tests`, dealt out in turn so neighbours with one heavy
    prefix are spread. `[[]]`, one run naming nothing, where there is no file to name."""
    files = sorted(p.relative_to(root).as_posix() for p in (root / tests).rglob("test_*.py"))
    return [dealt for i in range(count) if (dealt := files[i::count])] or [[]]


def tree_key(root: Path, run=subprocess.run) -> str | None:
    """A hash of the code a run here would test: the commit, the edits on top of it, the
    untracked files and the interpreter. None where git cannot say, which is no resume."""
    digest = hashlib.sha256(sys.version.encode())
    outputs = []
    try:
        for args in (
            ["rev-parse", "HEAD"],
            ["diff", "HEAD", "--binary", "--no-ext-diff"],
            ["ls-files", "--others", "--exclude-standard", "-z"],
        ):
            done = run(["git", *args], cwd=root, capture_output=True)
            if done.returncode != 0:
                return None
            outputs.append(done.stdout)
        untracked = [name.decode("utf-8") for name in outputs[-1].split(b"\0") if name]
        outputs += [(root / name).read_bytes() for name in untracked]
    except (OSError, UnicodeDecodeError):
        return None
    for output in outputs:
        digest.update(len(output).to_bytes(8, "big") + output)
    return digest.hexdigest()


def finished(record: Path, key: str) -> dict[str, str]:
    """Part -> its artifact text, for what a stopped run at `key` had finished."""
    try:
        data = json.loads(record.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("key") != key:
        return {}
    done = data.get("done")
    return done if isinstance(done, dict) else {}


def run(
    groups: list[list[str]], one: Callable[[list[str]], str], record: Path, key: str | None
) -> list[str]:
    """`one` over each group: the artifact texts, empty for a pass, in order.

    With a `key`, each is written to `record` as it ends and one already there is not run
    again. A part that failed is kept too: its text goes into the artifact at the end.
    """
    done = finished(record, key) if key else {}
    texts = []
    for number, group in enumerate(groups, 1):
        name = " ".join(group)
        if name in done:
            verdict = "FAILED" if done[name] else "passed"
            print(f"run-tests: part {number}/{len(groups)} {verdict} before the run was stopped")
        else:
            print(f"run-tests: part {number}/{len(groups)}", flush=True)
            done[name] = one(group)
            if key:
                _write(record, key, done)
        texts.append(done[name])
    record.unlink(missing_ok=True)
    return texts


def _write(record: Path, key: str, done: dict[str, str]) -> None:
    """Replaced whole, since the stop this exists for can land during the write."""
    record.parent.mkdir(parents=True, exist_ok=True)
    partial = record.with_suffix(".tmp")
    partial.write_text(json.dumps({"key": key, "done": done}), encoding="utf-8")
    partial.replace(record)
