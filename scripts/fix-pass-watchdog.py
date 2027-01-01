#!/usr/bin/env python3
"""Supervise the fix pass: keep it current, run it, and repair it when it cannot run.

`fix-pass.py` files everything that goes wrong *inside* a pass on the harness-defect
ledger, and sends the devkit session at it. That covers every failure but its own: a
pass that dies on an import, hangs, or refuses to start files nothing and sends no one,
and so the one component that fixes the rest was the one nothing fixed. This is what the
scheduled task runs instead, and it shares no code with the pass on purpose -- standard
library, plus the ledger writer and the tier names from `scripts/hooks/`, which are
vendored everywhere and change least.

1. **Keep the pass current.** The scheduled pass runs from the static devkit checkout, so
   a fix to it merged on GitHub did nothing until someone pulled. Before each pass the
   checkout is fast-forwarded to `origin/<default>` -- only when it is on that branch,
   clean, and not a linked worktree. When it cannot be, that is filed: the pass is
   running stale code, and nothing else would say so.
2. **Run it**, with a timeout below the task's own interval -- and once more, current
   again, when it exits `STALE`: a merge to its `scripts/` landed after step 1, so it
   held every session rather than route them with the code it started on.
3. **Judge it.** Exit 0 and 1 are the pass reporting on the world. Anything else -- a
   traceback, a timeout, a preflight refusal -- is the pass itself failing, filed as a
   `fix-pass-finding` with the output kept beside the ledger. A run that hung in this file
   instead, and was ended by the scheduler, is filed by the next one (`file_lost_runs`).
4. **Repair it**, in `dispatch` mode: cut a fresh devkit worktree off `origin/<default>`,
   put the output in it, and send one `claude --bg` session at the pass itself. Once
   per failure signature per devkit commit, so a pass that keeps failing the same way
   is repaired once per attempt at a fix, not once per half hour. "Commit" is both the
   one the pass ran and `origin/<base>`'s tip (`rescue_key`): the pass follows `green`,
   so behind a red `main` a merged fix never moved the first, and a crash fixed on `main`
   was rescued once and then left for twelve hours. A rescue sent there is told that
   `main`'s gate is its job too (`rescue_prompt`). A rescue whose intent
   is waiting while the pass still cannot run is shipped from here, since the pass that
   would ship it is the thing that is broken.

Tested in `tests/test_fix_pass_watchdog.py`.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "hooks"))
import fix_switch
import harness_events
import worktree_tiers

REPO_ROOT = Path(__file__).resolve().parents[1]

PASS = REPO_ROOT / "scripts" / "fix-pass.py"
ARTIFACT = Path("logs") / "fix-pass.log"
FAILURE_LOG = Path("logs") / "fix-pass.watchdog.log"
STATE_NAME = "fix-pass-watchdog.json"
EVENT = "fix-pass-finding"
# Under the task's half-hour interval, so two passes never overlap.
TIMEOUT = _dt.timedelta(minutes=25)
MIN_RERUN = _dt.timedelta(minutes=5)
# `fix-pass.WINDOW_ENV`, spelled here because this file imports nothing the pass does: the
# seconds this run of the pass has before it is stopped, which it launches no session past.
WINDOW_ENV = "DEVKIT_FIX_PASS_SECONDS"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
RESCUE_PREFIX = "agent/fix-pass-rescue"
INTENT = Path("logs") / "ship-intent.md"
# `fix_reports.ORIGIN_FILE`, spelled here because this file imports nothing the pass
# does: the mark that makes a tree's PR fixer work, which merges itself once green.
ORIGIN_FILE = Path("logs") / "fix-origin"
AUTOMERGE_LABEL = "automerge"  # sweep.AUTOMERGE_LABEL

# `fix_send.EXIT_STALE`, spelled here because this file imports nothing the pass does:
# the pass's code moved on `origin` after step 1, so it sent no one and wants a rerun.
STALE = 75
# How the pass reports on the world, as opposed to failing itself.
REPORTED = (0, 1, STALE)
# `git_trust.AUTH_SETTING`, spelled here because this file imports nothing the pass does, and
# because self-update fetches before the pass has set it anywhere: GitHub answers a
# blocked address's anonymous fetch 403, which git never takes to its credential helper,
# so a fetch of a public repository failed while pushes went through (902dad3f).
GITHUB_AUTH = ("-c", "http.https://github.com/.proactiveAuth=basic")


# Seconds any one `git` or `gh` call of the watchdog's own may take before it is ended with
# its whole tree (`bounded`); its returncode is then `TIMED_OUT`, `timeout(1)`'s spelling.
# Unbounded, the 20:30 fire of 2026-10-09 spent 41 minutes in its own git calls before its
# pass started at 21:11, and the 21:00 fire was skipped behind it (ebf74c37).
CALL_TIMEOUT = 120
TIMED_OUT = 124


def bounded(
    argv: list[str], cwd: Path, timeout: float = CALL_TIMEOUT
) -> subprocess.CompletedProcess[str]:
    """`argv` run in `cwd`, its output decoded as UTF-8, ended with every process under
    it past `timeout` seconds. The output goes to temporary files and the wait is on the
    process, for `run_pass`'s reason: `git fetch`'s `git-remote-https` and a credential
    helper hold a pipe after `subprocess.run(timeout=)` has killed `git` alone."""
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        process = subprocess.Popen(
            argv,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=err,
            creationflags=NO_WINDOW,
            start_new_session=sys.platform != "win32",
        )
        try:
            code = process.wait(timeout=timeout)
            ended = ""
        except subprocess.TimeoutExpired:
            end_tree(process)
            code, ended = TIMED_OUT, f"\ntimed out after {timeout:g}s; ended it and its children"
        out.seek(0)
        err.seek(0)
        said = [f.read().decode("utf-8", "replace").replace("\r\n", "\n") for f in (out, err)]
    return subprocess.CompletedProcess(argv, code, said[0], (said[1] + ended).lstrip("\n"))


def git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return bounded(["git", *GITHUB_AUTH, *args], root)


def mode_of(argv: list[str], root: Path) -> str:
    """`--mode` when the caller passed one, else this PC's switch (`fix_switch`), else off."""
    if "--mode" in argv and argv.index("--mode") + 1 < len(argv):
        return argv[argv.index("--mode") + 1]
    return fix_switch.root_mode(root)


def _flag(argv: list[str], name: str) -> Path | None:
    if name in argv and argv.index(name) + 1 < len(argv):
        return Path(argv[argv.index(name) + 1])
    return None


def root_of(argv: list[str]) -> Path | None:
    """The projects root the pass was pointed at: `--root`, else None."""
    return _flag(argv, "--root")


def default_branch(root: Path) -> str:
    done = git(root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    name = done.stdout.strip().removeprefix("origin/") if done.returncode == 0 else ""
    return name or "main"


# --- 1. current ---------------------------------------------------------------------------


FETCH_ATTEMPTS = 2
FETCH_PAUSE_SECONDS = 5.0
_SHA = re.compile(r"\b[0-9a-f]{7,40}\b")
# How self-update says a fetch failed, and how many fires running it must before it is
# filed. The fetch is the one step that needs the network, and each of the four
# `pass-stale` rows it has filed (7599a153, a 2026-10-02 TLS reset, 6d06634e) healed at a
# later fire on its own, each after sending a session at nothing. The pass still runs and
# the note is still in its record; the next fire is the fix, and only one that is not
# says anything about the machine. Two fires are half an hour, which a stall can span:
# 2026-11-05 two fires running timed out up to 02:30 local and the next one's went through
# (bb04d04d), its cause never found. Six are three hours: a lost login or remote still
# files, and a stall that lasts that long is worth a session.
FETCH_FAILED = "could not fetch"
FETCH_STREAK = "fetch_failures"
FETCH_FIRES = 6
# A checkout off its branch or holding edits is a session at work there, most often for
# minutes: `land.py` run from the main checkout switches it to a `land/` branch until the
# merge, and a session whose worktree was reaped carries on in the main checkout. 55b2de76
# was filed four minutes after one such session's `git switch -c`, its work live and the
# pass right to leave it. Filed once it outlasts two hours of fires, like a fetch.
BUSY = "the checkout the pass runs from "
BUSY_STREAK = "busy_fires"
BUSY_FIRES = 4

# The branch `dependabot-automerge.yml` keeps at the newest commit whose gate passed.
GREEN = "green"
# How far it may trail the default branch before that is filed. A day: a red `main` gets a
# fixer within a pass and fix-or-revert within hours, so a day means the gate itself stopped.
GREEN_STALE_SECONDS = 24 * 60 * 60


def fetch(root: Path, base: str) -> str:
    """Fetch `origin/<base>`, once more after a pause; "" on success, else why not.

    Every fixer tree shares this checkout's refs, and a fixer fetching at the same moment
    holds `refs/remotes/origin/<base>`'s lock: at 06:00 on 2026-09-27, with #430 merged a
    minute before and a fixer mid-verification, the watchdog's fetch failed and was filed
    as a stale pass with no reason on record (7599a153). The reason is git's own last
    line, shas masked, so one cause is one ledger detail.

    A fetch that timed out is not retried: that second try is for a lock released in
    seconds, and a bound of minutes spent twice comes straight out of the pass's window.
    The 23:00 fire of 2026-11-03 began its pass nine minutes late, and the deadline then
    cut it off mid-ship."""
    said = ""
    for attempt in range(FETCH_ATTEMPTS):
        if attempt:
            time.sleep(FETCH_PAUSE_SECONDS)
        done = git(root, "fetch", "--quiet", "origin", base)
        if done.returncode == 0:
            return ""
        lines = (done.stderr or "").strip().splitlines()
        said = _SHA.sub("<sha>", lines[-1].strip()) if lines else f"git exited {done.returncode}"
        if done.returncode == TIMED_OUT:
            break
    return said


def worth_filing(
    state: dict, ok: bool, what: str, cut_off: Callable[[str], bool] | None = None
) -> bool:
    """Whether this fire's self-update result is a finding: any failure but a fetch, and
    a fetch that has now failed `FETCH_FIRES` fires running (`state` counts them).

    A fetch that failed because this machine has no network (`cut_off`, by default
    `harness_events.cut_off`) neither counts nor files: fc172488 was filed on 2026-11-12
    after six fires of a night without DNS, which no session could act on.

    A checkout busy with a session's work (`BUSY`) counts the same way, to `BUSY_FIRES`."""
    if not ok and what.startswith(BUSY):
        state.pop(FETCH_STREAK, None)
        state[BUSY_STREAK] = state.get(BUSY_STREAK, 0) + 1
        return state[BUSY_STREAK] >= BUSY_FIRES
    state.pop(BUSY_STREAK, None)
    if ok or not what.startswith(FETCH_FAILED):
        state.pop(FETCH_STREAK, None)
        return not ok
    if (cut_off or harness_events.cut_off)(what):
        return False
    state[FETCH_STREAK] = state.get(FETCH_STREAK, 0) + 1
    return state[FETCH_STREAK] >= FETCH_FIRES


def update_target(root: Path, base: str) -> str:
    """The ref the checkout follows: `origin/green` once it exists, else `origin/<base>`.

    Merging no longer means tested, and the pass is what repairs a bad merge: running one
    would break the repair of itself. `green` is the newest commit whose gate passed, so a
    red `main` leaves the pass on code that works and the fixers it sends cut from `main`.
    A repository with no `green` yet is one whose gate has not passed since it was added.

    Decided by the ref being known here, not by this fetch: a fetch that failed for a
    moment must leave the checkout on the last `green`, never move it to the unjudged tip.

    The refspec's source is spelled in full. `+green:...` exits 0 and writes no ref when
    the commit is already here, which it always is: `green` trails what `main` fetched.
    """
    ref = f"refs/remotes/origin/{GREEN}"
    git(root, "fetch", "--quiet", "origin", f"+refs/heads/{GREEN}:{ref}")
    known = git(root, "rev-parse", "--verify", "--quiet", ref)
    return f"origin/{GREEN}" if known.returncode == 0 else f"origin/{base}"


def stale_green(
    root: Path,
    base: str,
    limit: float = GREEN_STALE_SECONDS,
    clock: Callable[[], float] = time.time,
) -> str:
    """What to file when a commit has waited more than `limit` to reach `green`, else "".

    Following `green` means a broken gate stops the machine updating, quietly. Nothing
    should act on the tip while that lasts, but past this the wait stops being the safe
    answer and becomes the failure.

    Measured from the oldest commit `green` has not reached, against the clock. The gap
    between the two commits would call a quiet weekend followed by one merge days stale
    while that merge's gate was still running. Filed apart from `self_update`, whose False
    would also stop the rerun: the checkout is up to date with everything judged good.

    Only refs this fire refreshed are read. desktop-b9fc8vp came back on 2026-12-10 after
    a month off, its fetches failing as its network came and went, and read the
    `origin/green` and `origin/main` it last fetched on 2026-11-12, when `green` trailed:
    it filed a gate a day stale while `main`'s had passed all week (72e07b86).
    """
    ref = f"refs/remotes/origin/{GREEN}"
    for branch in (base, GREEN):
        spec = f"+refs/heads/{branch}:refs/remotes/origin/{branch}"
        if git(root, "fetch", "--quiet", "origin", spec).returncode != 0:
            return ""
    waiting = git(root, "log", "--reverse", "--format=%ct", f"{ref}..origin/{base}").stdout.split()
    try:
        oldest = int(waiting[0]) if waiting else 0
    except ValueError:
        return ""
    if not oldest or clock() - oldest <= limit:
        return ""
    return f"origin/{base} has commits {GREEN} has not reached in a day: its gate is not passing"


def self_update(root: Path) -> tuple[bool, str]:
    """Fast-forward the checkout the pass runs from; `(ok, what happened)`.

    A linked worktree is someone running the pass by hand from their own branch, and is
    left exactly as it is: that is not the stale-code failure.
    """
    if (root / ".git").is_file():
        return True, "a linked worktree -- left as it is"
    base = default_branch(root)
    branch = git(root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if branch != base:
        return False, f"{BUSY}is on {branch or '?'}, not {base}"
    if git(root, "status", "--porcelain", "--untracked-files=no").stdout.strip():
        return False, f"{BUSY}has uncommitted changes"
    if failed := fetch(root, base):
        return False, f"{FETCH_FAILED} origin/{base} -- {failed}"
    before = git(root, "rev-parse", "HEAD").stdout.strip()
    target = update_target(root, base)
    if git(root, "merge", "--ff-only", "--quiet", target).returncode != 0:
        return False, f"{base} has diverged from {target}"
    after = git(root, "rev-parse", "HEAD").stdout.strip()
    if before != after:
        return True, f"updated {before[:9]}..{after[:9]}"
    return True, "current" + trailing(root, base, target)


def trailing(root: Path, base: str, target: str) -> str:
    """What a checkout current with `green` still lacks of `origin/<base>`, or "".

    "current" alone read as running main's code: on 2026-11-11 the record said it all
    evening while the checkout sat a merged fix behind main, `green` held back by a release
    whose tag had not landed, and the scheduled job that fix was for kept failing on the
    code it replaced (c6c538d9)."""
    if target == f"origin/{base}":
        return ""
    counted = git(root, "rev-list", "--count", f"HEAD..origin/{base}").stdout.strip()
    if not counted.isdigit() or counted == "0":
        return ""
    return f" with {target}; {counted} commit(s) on origin/{base} wait for its gate"


# --- 2 and 3. run and judge ---------------------------------------------------------------


def console_python() -> str:
    """The console interpreter beside `sys.executable`: under the scheduler that is
    `pythonw.exe`, whose children Windows gives a visible console each, flag or not.
    A copy of `sweep.console_python`, since this file imports nothing the pass does."""
    executable = Path(sys.executable)
    console = executable.with_name("python.exe")
    if executable.name.lower() == "pythonw.exe" and console.exists():
        return str(console)
    return sys.executable


def run_pass(argv: list[str], timeout: _dt.timedelta = TIMEOUT) -> tuple[int | None, str]:
    """`(exit code or None on timeout, combined output)`.

    The pass runs in UTF-8 mode: dozens of its runners use `text=True` with no encoding,
    and on a cp1252 console a child's `”` killed their reader thread and lost output.
    It is told `timeout` too, so it can finish inside it rather than be stopped.

    Its output goes to a temporary file, and the wait is on the pass, never on an
    end-of-file: `subprocess.run(timeout=)` ends the child alone on Windows and then reads
    its pipes with no bound, and a `git commit` hook or a `claude --bg` launch the pass
    started holds them for as long as it runs. fd5af1b1: no pass recorded anything from
    05:39 to 09:37 local on 2026-10-08, and the 09:30 fire was skipped with this run
    still going -- `ship_intent._run_bounded`'s cause (#580), here in the watchdog.
    """
    window = str(int(timeout.total_seconds()))
    with tempfile.TemporaryFile() as spool:
        process = subprocess.Popen(
            [console_python(), str(PASS), *argv],
            stdout=spool,
            stderr=subprocess.STDOUT,
            env={**os.environ, "PYTHONUTF8": "1", WINDOW_ENV: window},
            creationflags=NO_WINDOW,
            start_new_session=sys.platform != "win32",
        )
        try:
            code: int | None = process.wait(timeout=timeout.total_seconds())
        except subprocess.TimeoutExpired:
            end_tree(process)
            code = None
        spool.seek(0)
        output = spool.read().decode("utf-8", "replace").replace("\r\n", "\n")
    return code, output


def end_tree(process: subprocess.Popen) -> None:
    """End `process` and everything under it that is still attached, then reap it by its
    exit. A copy of `ship_intent._end_tree`, since this file imports nothing the pass does."""
    try:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                capture_output=True,
                check=False,
                timeout=60,
                creationflags=NO_WINDOW,
            )
        else:
            os.killpg(process.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        process.kill()
        process.wait(timeout=60)
    except (OSError, subprocess.SubprocessError):
        pass


def run_current(
    argv: list[str], mode: str, notes: list[str], started: float | None = None
) -> tuple[int | None, str]:
    """Run the pass, and once more on the new code when it exits `STALE`.

    Only inside what is left of this fire's budget, counted from `started` (the fire's
    own `time.monotonic()`, now when None) so self-update's minutes are in it too and two
    passes still never overlap: the pass gets at least `MIN_RERUN`, and short of that for
    a rerun, the first run's record stands and the next fire routes it.
    """
    started = time.monotonic() if started is None else started
    spent = _dt.timedelta(seconds=time.monotonic() - started)
    code, output = run_pass(argv, max(TIMEOUT - spent, MIN_RERUN))
    if code != STALE or mode == "off":
        return code, output
    left = TIMEOUT - _dt.timedelta(seconds=time.monotonic() - started)
    moved = "watchdog: the pass's code moved under it --"
    if left < MIN_RERUN:
        notes.append(f"{moved} {int(left.total_seconds() // 60)} min left; the next fire routes")
        return code, output
    ok, what = self_update(REPO_ROOT)
    notes.append(f"{moved} self-update {what}; {'ran it again' if ok else 'not rerun'}")
    return run_pass(argv, left) if ok else (code, output)


THREAD_TRACE = re.compile(
    r"^Exception in thread [^\n]*\nTraceback \(most recent call last\):\n(?:[ \t][^\n]*\n)*(\S[^\n]*)",
    re.MULTILINE,
)
# Python's own, which starts at column 0. The words alone are not one: a finding the pass
# files can quote a project's traceback on a line of the record, and the 01:30 fire of
# 2026-11-05 finished cleanly, filed one, and had a rescue sent at it for doing so.
TRACEBACK = re.compile(r"^Traceback \(most recent call last\):", re.MULTILINE)
# What a session is sent at: the pass stopped. A refusal needs something outside the
# repository and a thread error left the pass running, so both are only filed.
RESCUED = ("pass-crashed", "pass-hung")


def judge(code: int | None, output: str) -> tuple[str, str]:
    """`(kind, detail)` when the pass itself failed; `("", "")` when it reported."""
    if code is None:
        return (
            "pass-hung",
            f"the fix pass ran past {int(TIMEOUT.total_seconds() // 60)} minutes and was stopped",
        )
    threads = THREAD_TRACE.findall(output)
    if code in REPORTED and not TRACEBACK.search(THREAD_TRACE.sub("", output)):
        # A background thread's traceback -- a reader thread that could not decode a
        # child's output -- lost output but did not stop the pass: filed, not rescued.
        return ("pass-thread-error", threads[0].strip()[:240]) if threads else ("", "")
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    last = lines[-1] if lines else f"exit {code}"
    kind = "pass-refused" if code == 2 and not TRACEBACK.search(output) else "pass-crashed"
    return kind, re.sub(r"\s+", " ", last)[:240]


# argparse's words for a flag the code no longer takes: the scheduled task was registered
# by older code. On 2026-12-10 desktop-b9fc8vp came back after a month, pulled devkit, and
# its fix pass, ship and reconcile tasks all still passed `--workspace`, retired by #901.
# The pass's own `installers` step is what re-registers them, and it is the pass refused,
# so they failed until the next logon or daily `installers` fire (eb071f34, 7061ed5a,
# 04755dca). The watchdog runs the same step itself instead.
STALE_ARGS = "error: unrecognized arguments:"
INSTALLERS = REPO_ROOT / "scripts" / "installers.py"
# `install-installers-schedule`'s task gives the same run thirty minutes; this leaves the
# pass's window to the next fire, which the re-registered task then runs.
INSTALLERS_TIMEOUT = 600


def stale_task(kind: str, detail: str) -> bool:
    """Whether the pass was refused for arguments its task carries and its code does not
    take (`STALE_ARGS`)."""
    return kind == "pass-refused" and STALE_ARGS in detail


def reregister(run: Callable[..., subprocess.CompletedProcess[str]] = bounded) -> str:
    """`installers.py maintain` from this checkout, which re-registers every job to what
    this code would register; what to note of it."""
    done = run([console_python(), str(INSTALLERS), "maintain"], REPO_ROOT, INSTALLERS_TIMEOUT)
    if done.returncode == 0:
        return "re-registered every job with installers.py maintain"
    said = (done.stdout + done.stderr).strip().splitlines()
    return f"installers.py maintain exited {done.returncode}: {said[-1] if said else ''}".strip()


RENEWED = "renewed_for"


def renew_task(
    state: dict,
    kind: str,
    detail: str,
    notes: list[str],
    run: Callable[[], str] | None = None,
) -> str:
    """Re-register the jobs once for a `stale_task` refusal; the kind still to file.

    Once per refusal (`state[RENEWED]`): a task that is refused again after its renewal
    was not stale, and is filed as the refusal it is, not renewed every half hour."""
    if state.get(RENEWED) == detail:
        return kind
    what = (run or reregister)()
    notes.append(f"watchdog: the task's arguments predate this code -- {what}")
    if not what.startswith("re-registered"):
        return kind
    state[RENEWED] = detail
    return ""


def judge_renewing(state: dict, code: int | None, output: str, notes: list[str]) -> tuple[str, str]:
    """`judge`, with a `stale_task` refusal renewed (`renew_task`) rather than filed; a
    pass that reported forgets the last renewal, so a later stale task is renewed too."""
    kind, detail = judge(code, output)
    if stale_task(kind, detail):
        return renew_task(state, kind, detail, notes), detail
    if code in REPORTED:
        state.pop(RENEWED, None)
    return kind, detail


def signature(kind: str, detail: str, head: str) -> str:
    """One failure at one devkit commit: what a rescue is rationed by."""
    shape = re.sub(r"\d+|0x[0-9a-f]+|'[^']*'", "N", detail)
    return hashlib.sha256(f"{kind}\n{shape}\n{head}".encode()).hexdigest()[:16]


def rescue_key(kind: str, detail: str, head: str, tip: str) -> str:
    """What a rescue is rationed by: the failure at the commit the pass ran *and* at
    `origin/<base>`'s tip.

    The finding is filed once per `signature`; a rescue is owed again whenever either
    commit moves, since either may carry the fix. Keyed on `head` alone, the 2026-11-27
    `NameError` was rescued once, its fix (#870) merged to a red `main`, `green` never
    moved, and every pass for twelve hours crashed with nobody sent."""
    return signature(kind, detail, f"{head}\n{tip}")


def behind_base(root: Path, base: str) -> str:
    """How many commits of `origin/<base>` the pass's checkout lacks, or "" for none."""
    counted = git(root, "rev-list", "--count", f"HEAD..origin/{base}").stdout.strip()
    return counted if counted.isdigit() and counted != "0" else ""


def load_state(path: Path) -> dict:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def file_once(
    state: dict, sig: str, kind: str, detail: str, evidence: str, now: _dt.datetime
) -> bool:
    """Record the finding unless this signature already was; whether it was recorded."""
    filed = state.setdefault("filed", {})
    if sig in filed:
        return False
    fields = (("project", "devkit"), ("detail", f"{kind}: {detail}"), ("evidence", evidence))
    harness_events.record(EVENT, fields, root=REPO_ROOT)
    filed[sig] = now.isoformat(timespec="seconds")
    return True


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=1, sort_keys=True) + "\n", encoding="utf-8")


# The state's key for the scheduled run under way: when it began, gone once it finished.
RUNNING = "running"
# `devkit_schtasks.DEFAULT_TIME_LIMIT` and `install-fix-pass-task.DEFAULT_INTERVAL_MINUTES`,
# spelled here because this file imports nothing the pass does.
TASK_LIMIT = _dt.timedelta(hours=1)
TASK_INTERVAL = _dt.timedelta(minutes=30)
# How far a run's own clock may be off the scheduler's: it starts a little after its task.
START_SLACK = _dt.timedelta(minutes=2)
LOST_RUN = "a run hung outside the pass, and the scheduler ended it at the task's time limit"
# `install-fix-pass-task.TASK_NAME`, spelled here for the same reason.
TASK_NAME = "devkit-fix-pass"
# The state's key for where in the scheduler's log the next look for ended runs starts.
LOOK_FROM = "ended_runs_look_from"
SCHEDULER_LOG = "Microsoft-Windows-TaskScheduler/Operational"
ENDED_AT_LIMIT = 329  # the event the scheduler writes when it ends a run at its time limit
EVENT_TIME = re.compile(r"<TimeCreated SystemTime=['\"]([^'\"]+)['\"]")


def moment(stamp: object) -> _dt.datetime | None:
    """The aware time `stamp` spells; None for anything else."""
    try:
        read = _dt.datetime.fromisoformat(str(stamp))
    except ValueError:
        return None
    return read if read.tzinfo else None


def ended_at_limit(since: _dt.datetime) -> list[str] | None:
    """When the scheduler ended each run of this task at its time limit since `since`, by
    its own log, which `devkit-elevated` keeps on; None when it cannot be read."""
    start = since.astimezone(_dt.UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    query = (
        f"*[System[(EventID={ENDED_AT_LIMIT}) and TimeCreated[@SystemTime>='{start}']]"
        f" and EventData[Data[@Name='TaskName']='\\{TASK_NAME}']]"
    )
    try:
        said = bounded(["wevtutil", "qe", SCHEDULER_LOG, f"/q:{query}", "/f:xml"], REPO_ROOT)
    except OSError:
        return None
    return EVENT_TIME.findall(said.stdout) if said.returncode == 0 else None


def left_by_the_last(began: object, now: _dt.datetime) -> list[str]:
    """`[began]` when the run that left that start behind was gone for the time limit.

    What is left to go by where the scheduler's log says nothing. The next run after an
    ended one comes within an interval of the limit. Sooner, that run was stopped by someone
    or by a restart; later, the PC was off or asleep, and what ended it cannot be told."""
    start = moment(began)
    if start is None:
        return []
    late = TASK_LIMIT + TASK_INTERVAL + START_SLACK
    return [str(began)] if TASK_LIMIT - START_SLACK <= now - start <= late else []


def file_lost_runs(state: dict, began: object, now: _dt.datetime) -> int:
    """File each scheduled run the task's time limit ended since the last look, `began` being
    the start the last run left behind; how many were filed.

    A run hung in the watchdog itself, not in the pass `run_pass` bounds, can say nothing.
    The scheduler's Last Result cannot be left to: the limit is a whole number of intervals,
    so the run is ended in the second the next one starts, whose result often overwrites the
    failure (4 of 10 real tasks of that shape, 2026-12-28), and
    `schedule_health.OVERLAP_EXPECTED` excuses the fire it refused before that. Its log keeps
    every such end, a run hung before it could leave a start included."""
    since = moment(state.get(LOOK_FROM)) or now - TASK_LIMIT - TASK_INTERVAL - START_SLACK
    lost = ended_at_limit(since)
    # The log may show an end only after the run that began right after it has looked: 1 of
    # 10 real ones, 2026-12-28. So the next look starts before this one, never after it, and
    # after a log that could not be read it starts where this one did.
    look_from = since if lost is None else max(since, now - START_SLACK)
    if not lost:
        lost = left_by_the_last(began, now)
        if lost:  # filed by its start, so the end the log shows later is not another run
            look_from = now + START_SLACK
    state[LOOK_FROM] = look_from.isoformat()
    evidence = str(REPO_ROOT / ARTIFACT)
    return sum(  # signed by its time: every such run is filed, and once
        file_once(state, signature("pass-hung", LOST_RUN, at), "pass-hung", LOST_RUN, evidence, now)
        for at in lost
    )


def run_began(argv: list[str], path: Path | None, state: dict, now: _dt.datetime) -> None:
    """Leave this scheduled run's start for the next, then file the runs lost before it."""
    if path and "--scheduled" in argv:
        began = state.get(RUNNING)
        state[RUNNING] = now.isoformat()
        save_state(path, state)
        file_lost_runs(state, began, now)
        save_state(path, state)  # this run may hang too, and what it filed stays filed


def run_over(argv: list[str], path: Path | None, state: dict) -> None:
    """Save the state of a run that finished; a run by hand leaves a scheduled one's start."""
    if "--scheduled" in argv:
        state.pop(RUNNING, None)
    if path:
        save_state(path, state)


# --- 4. repair ----------------------------------------------------------------------------


def rescue_prompt(kind: str, detail: str, branch: str, behind: str = "", base: str = "main") -> str:
    """What the rescue session is told. It retires the finding `file_once` filed, against
    its own branch: unretired, the pass's next ledger sweep was sent at the same defect
    while the rescue's PR was in review (755ee62b, #564).

    `behind` is `behind_base`'s count. When the pass trails `origin/<base>`, a fix merged
    there does not reach the pass until `<base>`'s gate passes and `green` moves, so the
    red gate is in scope: told to fix the crash and stop, #870's rescue merged a fix
    that could not deploy, and no session went at the two tests holding `green` back."""
    if behind:
        scope = (
            f"The pass runs from origin/green, the newest commit whose PR Gate passed, and "
            f"that checkout is {behind} commit(s) behind origin/{base}: nothing merged to "
            f"{base} reaches the pass until {base}'s PR Gate is green. So first see whether "
            f"{base} already fixes this failure. If it does, or {base}'s gate is red, make "
            f"that gate green in the same PR -- its failing tests are in the newest failed "
            f"run of gh run list --branch {base} --workflow 'PR Gate' -- or your fix will "
            "never run. Nothing else is in scope"
        )
    else:
        scope = "Nothing else is in scope"
    return (
        f"The scheduled fix pass itself is failing ({kind}): {detail}. Its full output is in "
        f"{FAILURE_LOG.as_posix()} in this worktree, which is devkit on the fresh branch "
        f"{branch} off the default branch. You are the fix pass's own repair: find why "
        "scripts/fix-pass.py, or a module it loads, fails this way; fix it with a regression "
        "test that fails without the fix; then ship it as .claude/ship-intent.md says and stop. "
        f"{scope}, and nothing else is shipped until the pass runs again. Once the "
        f"fix is in your intent, retire the {EVENT} group whose detail starts `{kind}:` -- "
        "its id is in python scripts/harness_triage.py's output -- with python "
        "scripts/harness_triage.py --resolve-like <id> --note <what fixed it> --pr "
        f"{branch}, so no ledger session is sent at it while your PR is open."
    )


def home(root: Path) -> Path:
    """The main checkout `root` belongs to: where a rescue tree is cut and looked for.
    Run from a linked worktree -- the supervisor's -- the rescue landed inside it."""
    try:
        found = git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    except OSError:
        return root
    common = Path(found.stdout.strip())
    return common.parent if found.returncode == 0 and common.is_absolute() else root


# `agent_tabs.FILE_WRITES`, spelled here because this file imports nothing the pass does;
# `test_fix_pass_watchdog` holds the two equal. A rescue launched without it is told by
# bypass mode's own system text to edit through heredocs.
FILE_WRITES = (
    "Create and change files only with the Write and Edit tools -- never a shell heredoc, "
    "sed -i, or a script run through Bash that writes a file. A shell patch whose search "
    "text is not in the file changes nothing and says nothing, where Edit refuses. This "
    "overrides any other guidance to make file changes through the shell. The one "
    "exception is a .env of secrets, which a Read would put in the transcript: change its "
    "keys with python scripts/hooks/env-keys.py, which never prints a value."
)


def is_elevated() -> bool:
    """`agent_tabs.is_elevated`, spelled here because this file imports nothing the pass
    does; False off Windows."""
    if sys.platform != "win32":  # also what tells mypy `windll` exists below
        return False
    import ctypes

    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


def token_flags() -> list[str]:
    """`fixer_token.flags`, spelled here for the same reason: a rescue is owed most on a PC
    whose login lapsed. `test_fix_pass_watchdog` holds the two equal."""
    given = os.environ.get("DEVKIT_FIXER_TOKEN_FILE")
    file = Path(given) if given else Path.home() / ".devkit" / "fixer-login" / "settings.json"
    try:
        fresh = time.time() - file.stat().st_mtime < 365 * 24 * 3600
    except OSError:
        return []
    return ["--settings", str(file)] if fresh else []


class Lag(NamedTuple):
    """How far the pass's checkout trails `origin/<base>`: `behind_base`'s count, "" for
    none, and the base, "" for the rescue tree's own default branch."""

    behind: str = ""
    base: str = ""


NO_LAG = Lag()


def rescue(
    root: Path,
    kind: str,
    detail: str,
    output: str,
    now: _dt.datetime,
    lag: Lag = NO_LAG,
) -> str:
    """Cut a fresh devkit worktree and send one background session at the pass; what happened.

    Refused from an elevated process, for `agent_tabs.ELEVATED`'s reason: the service a
    `claude --bg` starts runs as whoever asked, and one started elevated shuts every
    scheduled launch out until it exits -- eight hours, the one time it was measured."""
    claude = shutil.which("claude")
    if not claude:
        return "no rescue: claude is not on PATH"
    if is_elevated():
        return "no rescue: this process is elevated; run the watchdog from a shell that is not"
    behind, base = lag.behind, lag.base or default_branch(root)
    stamp = now.strftime("%m%d-%H%M")
    branch = f"{RESCUE_PREFIX}-{stamp}"
    tree = root / ".claude" / "worktrees" / f"fix-pass-rescue-{stamp}"
    git(root, "fetch", "--quiet", "origin", base)
    added = git(root, "worktree", "add", "--no-track", "-b", branch, str(tree), f"origin/{base}")
    if added.returncode != 0:
        if added.returncode == TIMED_OUT:
            # Ended by force, git leaves half a checkout locked `initializing`, which every
            # reaper reads as a session's: two stood here, one for nine days. Nobody was
            # ever in it, and its branch holds no commit.
            git(root, "worktree", "remove", "--force", "--force", str(tree))
            git(root, "branch", "-D", branch)
        return f"no rescue: could not cut {branch}: {added.stderr.strip()[-200:]}"
    (tree / FAILURE_LOG).parent.mkdir(parents=True, exist_ok=True)
    (tree / FAILURE_LOG).write_text(output, encoding="utf-8")
    (tree / ORIGIN_FILE).write_text("fix-pass\n", encoding="utf-8")
    done = subprocess.run(
        # As `agent_tabs.background_argv` launches: no question nobody will answer, no
        # MCP server, `--` so the variadic flag cannot swallow the prompt, and named for
        # its tree (`agent_tabs.session_name`) so `claude agents` says which one it is.
        # And with the file-writes rule appended to its system prompt (`FILE_WRITES`).
        [
            claude,
            "--bg",
            *token_flags(),
            "--name",
            f"{root.name}/{tree.name}",
            "--append-system-prompt",
            FILE_WRITES,
            "--strict-mcp-config",
            "--disallowedTools",
            "AskUserQuestion",
            "--",
            rescue_prompt(kind, detail, branch, behind, base),
        ],
        cwd=tree,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        creationflags=NO_WINDOW,
    )
    return (
        f"rescue sent in {tree}"
        if done.returncode == 0
        else f"no rescue: claude --bg exited {done.returncode}"
    )


def carried_on(tree: Path) -> str:
    """Why `tree` is an older copy of a session another PC went on with
    (`carried_sessions.gone_on`), or "". Imported here and not above: a module that does
    not load is what this file exists to repair, and must not stop the repair shipping."""
    try:
        import carried_sessions
    except (ImportError, SyntaxError, NameError, AttributeError) as exc:
        print(f"watchdog: carried sessions not asked: {type(exc).__name__}: {exc}")
        return ""
    gone = carried_sessions.gone_on(tree)
    return gone.text if gone else ""


def ship_rescues(root: Path) -> list[str]:
    """Commit, push and open the PR for every rescue tree holding an intent.

    The pass's own shipper is what is broken, so this is the minimum of it: no fixers,
    no state file. The intent is kept as `ship-intent.shipped.md`, as the pass keeps it.
    """
    shipped = []
    for tree in sorted((root / ".claude" / "worktrees").glob("fix-pass-rescue-*")):
        intent = tree / INTENT
        if not intent.is_file():
            continue
        branch = git(tree, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        if why := carried_on(tree):
            shipped.append(f"{branch}: held: {why}")
            continue
        subject = next(
            (
                line.strip("# ")
                for line in intent.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ),
            "",
        )
        steps = (("add", "-A"), ("commit", "-F", str(INTENT)), ("push", "-u", "origin", branch))
        failed = next((" ".join(s) for s in steps if git(tree, *s).returncode != 0), "")
        if not failed:
            pr = [
                "gh",
                "pr",
                "create",
                "--head",
                branch,
                "--title",
                subject,
                "--body-file",
                str(INTENT),
                "--label",
                AUTOMERGE_LABEL,
            ]
            failed = "" if bounded(pr, tree).returncode == 0 else "gh pr create"
        if not failed:
            intent.replace(intent.with_name("ship-intent.shipped.md"))
        shipped.append(f"{branch}: {'shipped' if not failed else 'FAILED at ' + failed}")
    return shipped


# --- the watch ----------------------------------------------------------------------------


def watch(argv: list[str], now: _dt.datetime | None = None) -> int:
    began = time.monotonic()
    now = now or _dt.datetime.now(_dt.UTC)
    root = root_of(argv)
    mode = mode_of(argv, root) if root else "off"
    notes: list[str] = []
    state_path = root / worktree_tiers.BOXES_DIR_NAME / STATE_NAME if root else None
    state = load_state(state_path) if state_path else {}
    run_began(argv, state_path, state, now)  # before anything here can hang
    head = git(REPO_ROOT, "rev-parse", "HEAD").stdout.strip()
    if mode != "off":
        ok, what = self_update(REPO_ROOT)
        notes.append(f"watchdog: self-update -- {what}")
        if worth_filing(state, ok, what):
            file_once(
                state, signature("pass-stale", what, head), "pass-stale", what, str(REPO_ROOT), now
            )
        if stale := stale_green(REPO_ROOT, default_branch(REPO_ROOT)):
            sig = signature("green-stale", stale, head)
            file_once(state, sig, "green-stale", stale, str(REPO_ROOT), now)
    code, output = run_current(argv, mode, notes, began)
    print(output, end="")  # pythonw.exe runs this job with sys.stdout None
    kind, detail = judge_renewing(state, code, output, notes)
    if kind:
        evidence = str(_write(FAILURE_LOG, output))
        head = git(REPO_ROOT, "rev-parse", "HEAD").stdout.strip()
        file_once(state, signature(kind, detail, head), kind, detail, evidence, now)
        notes.append(f"watchdog: the pass failed ({kind}): {detail}")
        if mode == "dispatch":
            notes += ship_rescues(home(REPO_ROOT))
            base = default_branch(REPO_ROOT)
            tip = git(REPO_ROOT, "rev-parse", f"origin/{base}").stdout.strip()
            key = rescue_key(kind, detail, head, tip)
            rescued = state.setdefault("rescued", {})
            if kind in RESCUED and key not in rescued:
                rescued[key] = now.isoformat(timespec="seconds")
                lag = Lag(behind_base(REPO_ROOT, base), base)
                sent = rescue(home(REPO_ROOT), kind, detail, output, now, lag)
                notes.append(f"watchdog: {sent}")
    run_over(argv, state_path, state)
    if notes:
        _write(ARTIFACT, "\n".join(notes).rstrip() + "\n", "a")
        print("\n".join(notes))
    return exit_code(code, kind)


def exit_code(code: int | None, kind: str) -> int:
    """What the scheduler's Last Result says of this fire: the pass's own report, `2`
    for a pass that failed itself -- and `0` for a `STALE` one left to the next fire,
    which routes it: nothing failed, and `75` read as a failed run."""
    if code == STALE and not kind:
        return 0
    return code if code in REPORTED and kind not in RESCUED else 2


def _write(relative: Path, text: str, mode: str = "w") -> Path:
    """Write the failed pass's output, or (`mode="a"`) add the watchdog's lines to the
    pass's record, which the pass rewrote this run."""
    path = REPO_ROOT / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open(mode, encoding="utf-8") as handle:
        handle.write(text)
    return path


def main(argv: list[str] | None = None) -> int:
    return watch(list(sys.argv[1:] if argv is None else argv))


if __name__ == "__main__":
    # The pass prints non-ASCII; a scheduled console is cp1252, and a crash writing the
    # record of a crash is the one this file cannot report.
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    sys.exit(main())
