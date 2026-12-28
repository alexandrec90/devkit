"""Measure for checks/hung-fix-pass-reported.toml: is a fix pass run that hung outside the pass,
and was ended at its task's time limit, on the ledger once the next run is over?

    hung_fix_pass_reported.py [CHECKOUT]

Runs `scripts/fix-pass-watchdog.py` of CHECKOUT, by default the one this file is in, as the
scheduled task does, three times, a process each, in a projects root and with a ledger of its
own in a temporary folder. The first run's git never answers, before the pass is started, and
it is ended from outside once the limit is up, which is what the scheduler does. The next two
finish. The limit is `LIMIT` seconds here in place of the task's hour, and the pass is a
script that does nothing. Prints three `name = value` lines:

- `runs_ended`: runs that hung and were ended;
- `ended_runs_reported`: `pass-hung` rows on the ledger after the second run;
- `finished_runs_reported`: rows the third run added.

Nothing of the machine's own is read or written, and no session is started: the scratch root
has no switch, so its mode is off. Stdlib only: `acceptance.py` runs it with the machine's
Python. Tested in `tests/test_check_hung_fix_pass.py`.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import subprocess
import sys
import tempfile
import time
from pathlib import Path

LIMIT = 4.0
# How long the hung run has to reach its hang, and a run that finishes to finish.
PATIENCE = 90.0
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def report(ended: int, reported: int, finished: int) -> str:
    return (
        f"runs_ended = {ended}\nended_runs_reported = {reported}\n"
        f"finished_runs_reported = {finished}"
    )


def one_run(checkout: Path, scratch: Path, hangs: bool) -> int:
    """One scheduled run of the checkout's watchdog, in this process."""
    sys.path[:0] = [str(checkout / "scripts"), str(checkout / "scripts" / "hooks")]
    path = checkout / "scripts" / "fix-pass-watchdog.py"
    spec = importlib.util.spec_from_file_location("fix_pass_watchdog", path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"error: {path} cannot be loaded")
    watchdog = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = watchdog
    spec.loader.exec_module(watchdog)

    def git(_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
        if hangs:
            (scratch / "hanging").touch()
            time.sleep(PATIENCE * 10)
        return subprocess.CompletedProcess(args, 0, "abc123\n", "")

    watchdog.git = git
    watchdog.REPO_ROOT = scratch / "devkit"
    watchdog.PASS = scratch / "pass.py"
    watchdog.TASK_LIMIT = dt.timedelta(seconds=LIMIT)
    watchdog.START_SLACK = dt.timedelta(seconds=1)
    return watchdog.watch(["--scheduled", "--root", str(scratch)])


def rows(scratch: Path) -> int:
    """The `pass-hung` rows on the scratch ledger."""
    logs = (scratch / "devkit" / "logs").glob("harness-events*.log")
    return sum(
        "fix-pass-finding" in line and "pass-hung" in line
        for log in logs
        for line in log.read_text(encoding="utf-8").splitlines()
    )


def probe(checkout: Path) -> tuple[int, int, int]:
    with tempfile.TemporaryDirectory(prefix="hung-fix-pass-") as name:
        scratch = Path(name)
        (scratch / "devkit" / "logs").mkdir(parents=True)
        (scratch / "pass.py").write_text("print('nothing to do')\n", encoding="utf-8")
        run = [sys.executable, str(Path(__file__).resolve()), str(checkout), str(scratch)]
        hung = subprocess.Popen([*run, "hang"], stdout=sys.stderr, creationflags=NO_WINDOW)
        try:
            give_up = time.monotonic() + PATIENCE
            while not (scratch / "hanging").exists():
                if hung.poll() is not None or time.monotonic() > give_up:
                    raise SystemExit("error: the run that was to hang never did")
                time.sleep(0.1)
            time.sleep(LIMIT)
            ended = int(hung.poll() is None)
        finally:
            hung.kill()
            hung.wait()

        def finish() -> int:
            subprocess.run(
                [*run, "finish"],
                stdout=sys.stderr,
                timeout=PATIENCE,
                check=True,
                creationflags=NO_WINDOW,
            )
            return rows(scratch)

        reported = finish()
        time.sleep(LIMIT)
        return ended, reported, finish() - reported


def main(argv: list[str]) -> int:
    checkout = Path(argv[1]).resolve() if len(argv) > 1 else Path(__file__).resolve().parents[1]
    if len(argv) > 3:
        return one_run(checkout, Path(argv[2]), argv[3] == "hang")
    print(report(*probe(checkout)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
