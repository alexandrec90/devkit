"""Measure for checks/session-scratch-tasks-left-out.toml: is a live agent session's scratch
task left out of the tasks nobody owns, however many commands it has, and one a session left
behind still named?

    session_scratch_tasks.py [CHECKOUT]

Registers the tasks of `plans` with the real Task Scheduler, asks it for its report, and hands
that to CHECKOUT's own `project_tasks.unowned`. Their job folders are made under a temporary
`.claude/jobs`, so no session's own folder is touched. No task ever fires: each is due in an
hour, and is deleted within seconds, or by the scheduler itself if this probe is killed.

One thing differs from a task a session makes. These are registered with an author, so that a
fix pass firing meanwhile does not file them, and it is blanked in the report before it is
judged, as the scheduler prints it for a task that has none.

Prints four `name = value` lines:

- `live_tasks`: tasks whose every command is in a live session's job folder;
- `live_tasks_unowned`: those of them named as unowned;
- `left_tasks`: tasks a session left behind, or that also run something else;
- `left_tasks_not_named`: those of them that are not named.

Stdlib only: `acceptance.py` runs it with the machine's Python. Tested in
`tests/test_check_session_scratch.py`.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from xml.sax.saxutils import escape

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
TWO_DAYS = 2 * 24 * 60 * 60
LIVE, OLD, GONE = "live0000", "old00000", "gone0000"


def plans(jobs: Path) -> dict[str, tuple[bool, list[Path]]]:
    """`{suffix: (is it a live session's, the scripts its commands run)}`."""
    script = {name: jobs / name / "tmp" / "scratch.py" for name in (LIVE, OLD, GONE)}
    found = {}
    for name, path in script.items():
        found[f"{name}-one"] = (name == LIVE, [path])
        found[f"{name}-two"] = (name == LIVE, [path, path.with_name("second.py")])
    found["mixed"] = (False, [script[LIVE], jobs.parent.parent / "not-scratch.py"])
    return found


def lay_out(jobs: Path, now: float) -> None:
    """The folders of a session heard from now and of one last heard from two days ago."""
    for name, heard in ((LIVE, now), (OLD, now - TWO_DAYS)):
        (jobs / name / "tmp").mkdir(parents=True)
        state = jobs / name / "state.json"
        state.write_text("{}", encoding="utf-8")
        os.utime(state, (heard, heard))


def document(scripts: list[Path], now: dt.datetime, author: str) -> str:
    """A task of one command per script, due in an hour and expiring a minute later."""
    due = now + dt.timedelta(hours=1)
    ends = due + dt.timedelta(minutes=1)
    commands = "".join(
        f"<Exec><Command>{escape(sys.executable)}</Command>"
        f"<Arguments>{escape(f'"{script}"')}</Arguments></Exec>"
        for script in scripts
    )
    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">'
        f"<RegistrationInfo><Author>{author}</Author></RegistrationInfo>"
        f"<Triggers><TimeTrigger><StartBoundary>{due:%Y-%m-%dT%H:%M:%S}</StartBoundary>"
        f"<EndBoundary>{ends:%Y-%m-%dT%H:%M:%S}</EndBoundary></TimeTrigger></Triggers>"
        "<Settings><DeleteExpiredTaskAfter>PT0S</DeleteExpiredTaskAfter></Settings>"
        f"<Actions>{commands}</Actions></Task>\n"
    )


def authorless(report: str, author: str) -> str:
    """The scheduler's CSV with `author` printed as it prints a task that has none."""
    out = io.StringIO()
    writer = csv.writer(out, quoting=csv.QUOTE_ALL)
    for row in csv.reader(io.StringIO(report)):
        writer.writerow(["N/A" if cell == author else cell for cell in row])
    return out.getvalue()


def tally(tasks: dict[str, bool], unowned: list[str]) -> str:
    """The four lines, from `{task: is it a live session's}` and the tasks named."""
    live = [name for name, is_live in tasks.items() if is_live]
    left = [name for name, is_live in tasks.items() if not is_live]
    return (
        f"live_tasks = {len(live)}\n"
        f"live_tasks_unowned = {sum(name in unowned for name in live)}\n"
        f"left_tasks = {len(left)}\n"
        f"left_tasks_not_named = {sum(name not in unowned for name in left)}"
    )


def schtasks(*args: str) -> str:
    done = subprocess.run(
        ["schtasks", *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        creationflags=NO_WINDOW,
    )
    if done.returncode != 0:
        said = (done.stderr or done.stdout).strip()
        raise SystemExit(f"error: schtasks {args[0]} exited {done.returncode}: {said}")
    return done.stdout


def probe(checkout: Path, scratch: Path) -> str:
    sys.path.insert(0, str(checkout / "scripts"))
    import project_tasks

    now = dt.datetime.now()  # a task's boundary is local time
    jobs = scratch / ".claude" / "jobs"
    lay_out(jobs, now.timestamp())
    prefix = author = f"probe-scratch-{os.getpid()}"
    tasks: dict[str, bool] = {}
    try:
        for suffix, (is_live, scripts) in plans(jobs).items():
            name = f"{prefix}-{suffix}"
            path = scratch / f"{suffix}.xml"
            path.write_text(document(scripts, now, author), encoding="utf-16")
            schtasks("/Create", "/TN", name, "/XML", str(path), "/F")
            tasks[name] = is_live
        report = authorless(schtasks("/Query", "/FO", "CSV", "/V"), author)
        return tally(tasks, project_tasks.unowned(report, []))
    finally:
        for name in tasks:
            subprocess.run(
                ["schtasks", "/Delete", "/TN", name, "/F"],
                capture_output=True,
                check=False,
                timeout=60,
                creationflags=NO_WINDOW,
            )


def main(argv: list[str]) -> int:
    checkout = Path(argv[1]).resolve() if len(argv) > 1 else Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(prefix="session-scratch-") as scratch:
        print(probe(checkout, Path(scratch).resolve()))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
