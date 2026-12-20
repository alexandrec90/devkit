"""Measure for checks/task-interpreters-resolved.toml: does any devkit scheduled task still
run an interpreter through a link or junction?

devkit #1197 promised that every task names its `pythonw.exe` with every link and
junction resolved, and that `installers.py`'s scheduled `maintain` re-registers a task
still naming uv's minor-version junction (`cpython-3.14-windows-x86_64-none`), which an
SSH login cannot traverse. On desktop-ml5f3pj on 2026-12-20, the scheduled run left
`devkit-dashboards`, `devkit-fix-pass` and `devkit-notify` on the junction and called
them current.

Reads this PC's own tasks and prints two `name = value` lines:

- `devkit_tasks`: the `devkit-*` tasks registered here;
- `junction_tasks`: those whose `<Command>` or `<Arguments>` names an interpreter that
  exists but whose path goes through a link or junction.

Stdlib only: `acceptance.py` runs it with the machine's Python.
"""

from __future__ import annotations

import csv
import io
import os
import re
import subprocess
import sys

PREFIX = "devkit-"
# An interpreter path in a task's command line: quoted, or a run of non-blanks.
INTERPRETER = re.compile(r'"([^"]*?pythonw?\.exe)"|(\S*?pythonw?\.exe)\b', re.IGNORECASE)
FIELD = re.compile(r"<(Command|Arguments)>(.*?)</\1>", re.DOTALL)


def task_names(listing: str) -> list[str]:
    """The `devkit-*` task names in `schtasks /query /fo csv /nh` output, root folder only."""
    names = []
    for row in csv.reader(io.StringIO(listing)):
        if row and row[0].startswith("\\" + PREFIX):
            names.append(row[0][1:])
    return sorted(set(names))


def interpreters(document: str) -> list[str]:
    """Every interpreter path a task's XML names in its `<Command>` or `<Arguments>`."""
    found = []
    for _, text in FIELD.findall(document):
        for quoted, bare in INTERPRETER.findall(text):
            found.append(quoted or bare)
    return found


def through_link(path: str) -> bool:
    """`path` exists and is not its own real path: a link or junction lies on the way."""
    if not os.path.isfile(path):
        return False
    real = os.path.realpath(path)
    return os.path.normcase(real) != os.path.normcase(os.path.abspath(path))


def readings(documents: dict[str, str]) -> dict[str, int]:
    """The two counts, from each task's XML."""
    junctions = sum(
        1 for doc in documents.values() if any(through_link(p) for p in interpreters(doc))
    )
    return {"devkit_tasks": len(documents), "junction_tasks": junctions}


def query(argv: list[str]) -> str:
    done = subprocess.run(argv, capture_output=True, text=True, timeout=60, check=False)
    return done.stdout if done.returncode == 0 else ""


def main() -> int:
    names = task_names(query(["schtasks", "/query", "/fo", "csv", "/nh"]))
    documents = {name: query(["schtasks", "/query", "/tn", name, "/xml"]) for name in names}
    for name, value in readings(documents).items():
        print(f"{name} = {value}")
    for name, doc in documents.items():
        for path in interpreters(doc):
            if through_link(path):
                print(f"# {name}: {path}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
