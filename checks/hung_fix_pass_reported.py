"""Measure for checks/hung-fix-pass-reported.toml: is every fix pass run that hung outside the
pass, and that Task Scheduler ended at its time limit, on the ledger once a next run is over?

    hung_fix_pass_reported.py [CHECKOUT]

Task Scheduler runs it, from the task that is registered. The `devkit-fix-pass` task of this
PC is exported and registered again under scratch names, `PLANS` of them at once, with only
these changed (`scratch_document`): the interval is one minute, the shortest there is, and the
limit keeps its ratio to it; the script and `--root` name a scratch projects root; and the
task ends and deletes itself in case this probe is killed. Its interpreter, its flags and its
overlap policy stay, so a task registered without `--scheduled`, say, fails here too.

Each scratch root holds a copy of CHECKOUT's scripts, by default those of the checkout this
file is in. Three things differ from the real ones: the pass is a script that does nothing,
`TASK_NAME` in the watchdog is the scratch task's, and `HOOK` makes a run hang as its plan
says. `early` hangs while the watchdog is still importing, before it can note anything;
`git` hangs in its first git call, after it noted its start; `finish` runs to its end. Nothing
here ends a run: the scheduler does.

Prints four `name = value` lines:

- `runs_ended`: runs the scheduler ended at the limit, by its own log;
- `ended_runs_reported`: how many of those are `pass-hung` rows on their ledger;
- `finished_runs`: runs that went to their end, two or more after the last hang of each task;
- `finished_runs_reported`: `pass-hung` rows beyond the runs that were ended.

How many ended runs had the next one start in the same two seconds, the symptom's own
condition, goes to stderr: it is the scheduler's to decide, so it has no bound.

It takes five to eight minutes: two hung runs in a row, two minutes each at the scheduler's
shortest interval, then two that finish. No session is started and nothing of the machine's
own is written: a scratch root has no switch, so its mode is off. Stdlib only: `acceptance.py`
runs it with the machine's Python. Tested in `tests/test_check_hung_fix_pass.py`.
"""

from __future__ import annotations

import datetime as dt
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from xml.sax.saxutils import escape, unescape

EARLY, GIT, FINISH = "early", "git", "finish"
# What each task's runs do, in order; the last repeats. Two hung runs in a row, each way
# round, and one task that never hangs.
PLANS = (
    (EARLY, GIT, FINISH),
    (GIT, EARLY, FINISH),
    (EARLY, EARLY, FINISH),
    (GIT, GIT, FINISH),
    (GIT, EARLY, FINISH),
    (FINISH,),
)
FINISHED_EACH = 2
PATIENCE = dt.timedelta(minutes=12)
MINUTE = dt.timedelta(minutes=1)
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
SCHEDULER_LOG = "Microsoft-Windows-TaskScheduler/Operational"
STARTED, ENDED_AT_LIMIT = 100, 329

# Imported by the scratch copy of `fix_switch.py`, which the watchdog imports.
HOOK = """
import atexit, subprocess, time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUNS = ROOT / "runs"
plan = (ROOT / "plan").read_text().split()
nth = len(list(RUNS.glob("*.start")))
what = plan[min(nth, len(plan) - 1)]
(RUNS / f"{nth:02d}-{what}.start").touch()
atexit.register((RUNS / f"{nth:02d}-{what}.done").touch)
if what == "early":
    time.sleep(3600)
if what == "git":
    spawn = subprocess.Popen.__init__

    def held(self, args, *rest, **named):
        if list(args)[:1] == ["git"]:
            time.sleep(3600)
        spawn(self, args, *rest, **named)

    subprocess.Popen.__init__ = held
"""


def report(ended: int, reported: int, finished: int, wrongly: int) -> str:
    return (
        f"runs_ended = {ended}\nended_runs_reported = {reported}\n"
        f"finished_runs = {finished}\nfinished_runs_reported = {wrongly}"
    )


def run(argv: list[str]) -> str:
    done = subprocess.run(
        argv, capture_output=True, text=True, timeout=60, check=False, creationflags=NO_WINDOW
    )
    if done.returncode != 0:
        said = (done.stderr or done.stdout).strip()
        raise SystemExit(f"error: {' '.join(argv[:4])} exited {done.returncode}: {said}")
    return done.stdout


def swap(pattern: str, new: str, text: str) -> str:
    """`text` with the one match of `pattern` replaced; an error when it is not there once."""
    text, count = re.subn(pattern, lambda _match: new, text, flags=re.S)
    if count != 1:
        raise SystemExit(f"error: {count} matches for {pattern} where one was expected")
    return text


def minutes(document: str, tag: str) -> dt.timedelta:
    """The `PT..H..M` duration in the one `<tag>` of `document`."""
    found = re.findall(rf"<{tag}>PT(?:(\d+)H)?(?:(\d+)M)?</{tag}>", document)
    if len(found) != 1:
        raise SystemExit(f"error: the registered task has no single {tag} in hours and minutes")
    return dt.timedelta(hours=int(found[0][0] or 0), minutes=int(found[0][1] or 0))


def scratch_document(registered: str, script: Path, root: Path, now: dt.datetime) -> str:
    """The registered task's document, its times scaled to a one-minute interval and its
    action pointed at `script` and `root`."""
    interval = minutes(registered, "Interval")
    limit = minutes(registered, "ExecutionTimeLimit") / interval * MINUTE
    if not limit:
        raise SystemExit("error: the registered task has no time limit")
    seconds = f"PT{round(limit.total_seconds())}S"
    ends = now + PATIENCE + 3 * MINUTE
    text = swap(r"<Interval>.*?</Interval>", "<Interval>PT1M</Interval>", registered)
    text = swap(
        r"<ExecutionTimeLimit>.*?</ExecutionTimeLimit>",
        f"<ExecutionTimeLimit>{seconds}</ExecutionTimeLimit>",
        text,
    )
    text = swap(
        r"<StartBoundary>.*?</StartBoundary>",
        f"<StartBoundary>{now:%Y-%m-%dT%H:%M:%S}</StartBoundary>"
        f"<EndBoundary>{ends:%Y-%m-%dT%H:%M:%S}</EndBoundary>",
        text,
    )
    text = text.replace("<Enabled>false</Enabled>", "")  # the jobs may be stood down
    text = re.sub(r"\s*<URI>.*?</URI>", "", text)
    text = swap(
        "<Settings>", "<Settings><DeleteExpiredTaskAfter>PT0S</DeleteExpiredTaskAfter>", text
    )
    given = re.search(r"<Arguments>(.*?)</Arguments>", text, re.S)
    if given is None:
        raise SystemExit("error: the registered task gives its program no arguments")
    arguments = swap(
        r'"[^"]*[\\/]fix-pass-watchdog\.py"',
        f'"{script}"',
        unescape(given.group(1), {"&quot;": '"'}),
    )
    arguments = swap(r'--root "[^"]*"', f'--root "{root}"', arguments)
    return swap(r"<Arguments>.*?</Arguments>", f"<Arguments>{escape(arguments)}</Arguments>", text)


def lay_out(checkout: Path, root: Path, name: str, plan: tuple[str, ...]) -> Path:
    """A projects root whose devkit runs `plan` as the task `name`; its watchdog's path."""
    scripts = root / "devkit" / "scripts"
    (scripts / "hooks").mkdir(parents=True)
    (root / "devkit" / "logs").mkdir()
    (root / "runs").mkdir()
    (root / "plan").write_text(" ".join(plan), encoding="utf-8")
    for folder in ("", "hooks"):
        for source in (checkout / "scripts" / folder).glob("*.py"):
            shutil.copyfile(source, scripts / folder / source.name)
    (scripts / "fix-pass.py").write_text("print('nothing to do')\n", encoding="utf-8")
    (scripts / "hang_as_planned.py").write_text(HOOK, encoding="utf-8")
    with (scripts / "fix_switch.py").open("a", encoding="utf-8") as switch:
        switch.write("\nimport hang_as_planned\n")
    watchdog = scripts / "fix-pass-watchdog.py"
    text = swap(
        r'(?m)^TASK_NAME = "[^"\n]*"', f'TASK_NAME = "{name}"', watchdog.read_text(encoding="utf-8")
    )
    watchdog.write_text(text, encoding="utf-8")
    return watchdog


def task_name(checkout: Path) -> str:
    """The task whose ended runs CHECKOUT's watchdog looks for."""
    text = (checkout / "scripts" / "fix-pass-watchdog.py").read_text(encoding="utf-8")
    found = re.search(r'^TASK_NAME = "([^"\n]+)"', text, re.M)
    if found is None:
        raise SystemExit("error: the watchdog names no task")
    return found.group(1)


def times(name: str, event: int) -> list[dt.datetime]:
    """When the scheduler logged `event` for the task `name`."""
    query = f"*[System[(EventID={event})] and EventData[Data[@Name='TaskName']='\\{name}']]"
    out = run(["wevtutil", "qe", SCHEDULER_LOG, f"/q:{query}", "/f:xml"])
    return [dt.datetime.fromisoformat(at) for at in re.findall(r"SystemTime='([^']+)'", out)]


def rows(root: Path) -> int:
    """The `pass-hung` rows on the ledger of the devkit in `root`."""
    logs = (root / "devkit" / "logs").glob("harness-events*.log")
    return sum(
        "fix-pass-finding" in line and "pass-hung" in line
        for log in logs
        for line in log.read_text(encoding="utf-8").splitlines()
    )


def finished(root: Path) -> int:
    return len(list((root / "runs").glob("*.done")))


def tally(ended: list[int], reported: list[int], done: list[int]) -> tuple[int, int, int, int]:
    """The four values, from each task's counts: a row too many on one ledger never makes up
    for one missing on another."""
    pairs = list(zip(ended, reported, strict=True))
    right = sum(min(pair) for pair in pairs)
    return sum(ended), right, sum(done), sum(reported) - right


def met(ends: list[dt.datetime], starts: list[dt.datetime]) -> int:
    """How many of `ends` had a run start within two seconds."""
    return sum(any(abs((s - e).total_seconds()) <= 2 for s in starts) for e in ends)


def probe(checkout: Path, scratch: Path) -> tuple[int, int, int, int]:
    registered = run(["schtasks", "/Query", "/TN", task_name(checkout), "/XML"])
    tasks = {f"probe-hung-fix-pass-{os.getpid()}-{n}": p for n, p in enumerate(PLANS)}
    roots = [scratch / name for name in tasks]
    scripts = [
        lay_out(checkout, root, name, plan)
        for root, (name, plan) in zip(roots, tasks.items(), strict=True)
    ]
    first = dt.datetime.now() + dt.timedelta(seconds=10)  # the task's clock is local
    made: list[str] = []
    try:
        for name, root, script in zip(tasks, roots, scripts, strict=True):
            document = root / "task.xml"
            document.write_text(
                scratch_document(registered, script, root, first), encoding="utf-16"
            )
            run(["schtasks", "/Create", "/TN", name, "/XML", str(document), "/F"])
            made.append(name)
        give_up = time.monotonic() + PATIENCE.total_seconds()
        while min(map(finished, roots)) < FINISHED_EACH and time.monotonic() < give_up:
            time.sleep(2)
        time.sleep(2)  # the scheduler's log is written a moment after the run it is about
        ends = [times(name, ENDED_AT_LIMIT) for name in tasks]
        close = sum(met(e, times(name, STARTED)) for e, name in zip(ends, tasks, strict=True))
        print(f"{close} ended as the next one started", file=sys.stderr)
        return tally(
            [len(each) for each in ends], [rows(r) for r in roots], [finished(r) for r in roots]
        )
    finally:
        for name in made:
            for argv in (["/End", "/TN", name], ["/Delete", "/TN", name, "/F"]):
                subprocess.run(
                    ["schtasks", *argv],
                    capture_output=True,
                    check=False,
                    timeout=60,
                    creationflags=NO_WINDOW,
                )


def main(argv: list[str]) -> int:
    checkout = Path(argv[1]).resolve() if len(argv) > 1 else Path(__file__).resolve().parents[1]
    # A run ended a moment ago may still hold its folder.
    with tempfile.TemporaryDirectory(
        prefix="hung-fix-pass-", ignore_cleanup_errors=True
    ) as scratch:
        print(report(*probe(checkout, Path(scratch).resolve())))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
