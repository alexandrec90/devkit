#!/usr/bin/env python3
"""Hold a fix to a check written before it, and measured by this script, never by the fixer.

**The gap this closes.** The owner asks for a fix, a session reports it done, and nothing
changed. tvshell, 2026-12-10: asked to even out the speaker volume, a session added
LoudMax to Equalizer APO, said it "lifts quiet audio by up to 15 dB", wrote that it
"couldn't check from here that it actually loaded" and ended on "it should already be
running". LoudMax is a limiter: measured on 12-11 the gap between speech and music had
doubled, 14.3 dB to 28.5. The owner had asked for that fix, and for end-to-end tests,
several times. Telling sessions to verify did not work, because the session doing the
work was also the one judging it. So the judging moves out of that session:

1. **The check comes first.** A request that is a fix gets `checks/<id>.toml` in the
   project (`.claude/rules/session-scope.md`): the owner's request and symptom in their
   words, the commands that measure it on the real machine, and a pass condition with
   numbers (`Check`). It is written from the request, never from the code that changes.
2. **This module runs it.** Once the check is on origin's default branch, the half-hourly
   health run (`runtime_health.py`, after the deploy) measures it and records the numbers
   itself (`measured.json`). No Claude session is started. One was, until 2026-12-28, to
   judge whether each check measured what the owner asked; it cost a session per check
   and per edit, and robo QA (`robo_qa.py`) reads the same merges against their promises.
   So nothing here can tell a check that measures the wrong thing: writing it from the
   request, on the owner's real content, is what keeps it honest.
3. **Only the numbers close it.** A pass is every bound held. A missing number or a step
   that failed is a fail. Some silences say nothing about the fix, so they are none: a
   checkout off origin's tip, which would measure other code (801fca17), and a check whose
   own step could not reach the PC it reads over `ssh`, had no answer from it in time
   (`never_connected`), or could not reach GitHub (`github_away`), which is measured again
   on the next run, a fail only after `UNREACHED_DEADLINE` (`_hold_unreached`). So
   is one that missed while a container it `needs` was down, which is another project's to
   bring back (`needs_down`). A fail goes back to the project's
   fixer as a runtime health red, with the numbers and the commit judged in its output.
   Once origin's tip moves (the fixer's fix merged and deployed), a miss is a second fail;
   a pass closes it at any tip, since what broke it can be put right without a merge. A
   tip moved by a devkit adoption alone is no fix (`adoption_only`), and neither is any
   merge while no session has been sent at the fail (`fixer_sent`). The `MAX_FAILS`th fail,
   or the first on a PC that sends no fixers,
   leaves the check `reported`: no more of the project's fixers are sent, and
   `fix_checks.py` files it on the harness ledger. An edit to the check has it measured
   with a fresh count, and numbers that pass when it is measured again, once a day
   (`_reported`), close it; `reopen` does it by hand.
4. **A passed check keeps running.** Every health run measures it again,
   and a later change that breaks it is red as `health::check::<project>::<id>`
   (`finding_id`). That is one end-to-end test per fix, and it also reaches machine
   settings outside any repo, like an audio config, which no code test can. What the
   owner can switch off on purpose (tvshell's speaker leveller, from a tray icon) names
   that switch in `owner_switch`: while it prints `on = 0` the check is neither measured
   nor red (`switched_off`), and a switch that cannot be read never quiets it.
5. **A case that has not happened yet is waited for, never failed.** Some symptoms show
   only when the owner does something (tvshell's desk-media: a video left playing with
   nobody at the PC), and a plain `min` on the count of that failed the fix of an owner
   who was using the PC (c06c9924). Such a check names that count in `case`. While it is
   the only bound missed, the check is
   `waiting`: shown, counted as no fail, and measured on every health run
   until the case happens and the numbers pass or fail by themselves. A symptom seen in
   the meantime is a fail at once, and so is a case not seen by `CASE_DEADLINE`, or by
   the check's own `case_days`, since a wait must end: the check may be unable to see it.
6. **The owner sees the numbers.** A pass, a wait's start or a reported fail is a notice
   on the dashboard (`notices.py`; nothing is pushed to a device), as the measured values
   (`owner_message`), never as the fixer's summary.

State is per machine, under `logs/acceptance/<project>/<id>/`: the check measures this
machine (`on`, a hostname, pins it to one), and the fail count lives there too, so
editing the check file cannot reset it. An edit does have it judged again, passed or not.

Tested in `tests/test_acceptance.py`.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import re
import shutil
import socket
import sys
import time
import tomllib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collector_tasks
import deploy_merged
import fix_ledger
import machine_role
import notices
import projects_root
import sweep
import task_branch as tb

REPO_ROOT = Path(__file__).resolve().parents[1]

CHECKS_DIR = "checks"
STATE_DIR = Path("logs") / "acceptance"
STATE_FILE = "state.json"
MEASURED_FILE = "measured.json"
WORK_DIR = "work"
# A fixer's `measure --checkout`, apart from the health run's: each run empties its folder.
TREE_WORK_DIR = "work-tree"

# A check id is its file's stem: a slug, so it is a path segment and a finding id at once.
ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
# The fail that is reported rather than sent to another of the project's fixers.
MAX_FAILS = 2
# How long a reported check stands before it is measured again.
REPORTED_RETRY = _dt.timedelta(days=1)
# How long a check may wait for the owner's case before its absence is read as a fail.
CASE_DEADLINE = _dt.timedelta(days=14)
# The most a check's own `case_days` may ask for. Some real cases come about monthly
# (agent-terminal's updates that replace its exe): at two weeks such a check either goes
# red for nothing or counts something commoner than the symptom.
MAX_CASE_DAYS = 60
# How long a PC the check reads over ssh may stay unreachable before that is a fail.
UNREACHED_DEADLINE = _dt.timedelta(days=1)
# The exit ssh keeps for its own failures, and the line it prints when it never connected.
# Both are asked for: a refused key or host key is 255 too, and waiting mends neither.
SSH_FAILED = 255
NEVER_CONNECTED = re.compile(r"^ssh: (?:connect to host|Could not resolve hostname) ", re.MULTILINE)
# What `sweep`'s runner says of a step it ended, last, beside the exit `sweep.TIMED_OUT`: a
# remote command may exit with that code for reasons of its own.
STOPPED_WAITING = re.compile(r"^timed out after \d\S*s; ended it.*\s*\Z", re.MULTILINE)
# GitHub's own refusal of a step that asked it: this account's hour is spent, whatever the
# check is about, and the same step answers once the hour is over.
RATE_LIMITED = re.compile(r"API rate limit (?:already )?exceeded")
# A line a step printed that is about GitHub, not indented as the source a traceback quotes
# is, and how many of its last lines may say why it failed: git explains itself in five.
ABOUT_GITHUB = re.compile(r"^(?=\S).*?(?:github\.com|\bgh\b)")
LAST_WORDS = 6
# A Python step that raised on `gh` and left out what `gh` said (`github_away`), and the
# questions that tell: what is left of each hourly quota `gh` draws on, which costs none,
# and whether GraphQL answers, which can be down while the quota's REST is up.
SWALLOWED_GH = re.compile(r"Command '\['gh(?:\.exe)?', ")
QUOTA_LEFT = (
    *("gh", "api", "rate_limit"),
    *("--jq", ".resources.core.remaining, .resources.graphql.remaining"),
)
GRAPHQL_ANSWERS = ("gh", "api", "graphql", "--silent", "-f", "query={viewer{login}}")
# Each command's bound when the check names none, and the most it may name.
DEFAULT_TIMEOUT = 300.0
MAX_TIMEOUT = 1800.0
# When the build running now was installed (`installed_at`). pathswitch's tray-false-alarms
# counted one missed notice from a log, and with no moment to count from, no fix could ever
# turn it green again (96a98c8f).
SINCE_ENV = "DEVKIT_ACCEPTANCE_SINCE"
OUTPUT_KEPT = 4000

PENDING = "pending"  # on origin, never measured, or edited since
FAILED = "failed"  # its numbers missed; a fixer has it
PASSED = "passed"  # closed; re-measured on every health run
REPORTED = "reported"  # failed `MAX_FAILS` times; on the harness ledger (`fix_checks.py`)
WAITING = "waiting"  # the owner's case has not happened yet
STATUSES = (PENDING, FAILED, PASSED, REPORTED, WAITING)

# One measurement as a command prints it: `name = value`, a unit after it allowed.
READING = re.compile(r"^\s*([A-Za-z_][\w.-]*)\s*=\s*([-+]?\d+(?:\.\d+)?)\s*[A-Za-z%/]*\s*$")
# The same line with a value of any kind, which only a reader can use, cut to a line's length.
SAID = re.compile(r"^\s*([A-Za-z_][\w.-]*)\s+=\s+(\S.{0,199})")
# The comparisons a bound may make, and how each is said.
COMPARISONS = {
    "max": ("<=", lambda value, limit: value <= limit),
    "min": (">=", lambda value, limit: value >= limit),
    "below": ("<", lambda value, limit: value < limit),
    "above": (">", lambda value, limit: value > limit),
}
# The placeholders a command may use, replaced as text: braces anything else names (a
# device GUID) are left alone, which `str.format` would not do. `checkout` is the code being
# measured, and `deployed` the checkout the installed program runs from, whose `logs/` no
# worktree has: one folder but in a fixer's `measure --checkout` (`reading_installed`).
PLACES = ("checkout", "deployed", "work", "python", "home")
# The keys a check file says outside its `[measure.<name>]` tables.
TOP_LEVEL = (
    *("request", "symptom", "asked", "run", "on", "timeout", "owner_switch", "case"),
    *("case_days", "needs"),
)
# What an `owner_switch` command prints: `on = 1` while what the check measures is
# switched on, `on = 0` when the owner turned it off on purpose (tvshell's tray leveller).
SWITCH_READING = "on"

MISSED = "the measured numbers miss the pass condition"
# A wait that outlived the check's `case_days`: nothing says the system is wrong, so its
# fixer is sent at what decides whether the case was seen.
CASE_NEVER_SEEN = "the case the check waits for was not seen in the days it had"
FIND_THE_CASE = (
    "  Find out whether the case happened and the check missed it: read what its commands "
    "read, over those days. If it did, fix what records or counts it. If it did not, make "
    "the check see the case where the owner does meet it. Keep or tighten every existing "
    "bound."
)

Runner = Callable[..., object]
Git = sweep.Git


def now_stamp(now: _dt.datetime) -> str:
    return now.isoformat(timespec="seconds")


def _time(stamp: str) -> _dt.datetime | None:
    try:
        return _dt.datetime.fromisoformat(stamp) if stamp else None
    except ValueError:
        return None


# --- the check file ------------------------------------------------------------------------


@dataclass(frozen=True)
class Bound:
    """A pass condition on one measured value: every comparison given must hold."""

    name: str
    limits: tuple[tuple[str, float], ...]

    def holds(self, value: float) -> bool:
        return all(COMPARISONS[kind][1](value, limit) for kind, limit in self.limits)

    def said(self) -> str:
        return " and ".join(f"{COMPARISONS[kind][0]} {limit:g}" for kind, limit in self.limits)


@dataclass(frozen=True)
class Check:
    """One `checks/<id>.toml`. `problems` is what makes it unrunnable; parsing never raises."""

    id: str
    request: str = ""
    symptom: str = ""
    asked: str = ""
    run: tuple[str, ...] = ()
    bounds: tuple[Bound, ...] = ()
    on: str = ""
    timeout: float = DEFAULT_TIMEOUT
    owner_switch: tuple[str, ...] = ()
    case: str = ""
    case_days: float = CASE_DEADLINE.days  # how long the case may take to come about
    needs: tuple[str, ...] = ()  # containers that must be up for a miss to say anything
    digest: str = ""
    text: str = ""
    problems: tuple[str, ...] = ()


def _bound(name: str, raw: object) -> tuple[Bound | None, list[str]]:
    if not isinstance(raw, dict) or not raw:
        return None, [f"measure.{name} names no bound (max, min, below or above)"]
    limits, problems = [], []
    for kind, limit in raw.items():
        if kind in TOP_LEVEL:
            # TOML puts a key under the last table header above it, so an `on` written
            # at the end of the file lands here and the check would run everywhere.
            problems.append(
                f"measure.{name}.{kind}: `{kind}` is a top-level key; move it above the "
                "first [measure.<name>] table"
            )
        elif kind not in COMPARISONS:
            problems.append(f"measure.{name}.{kind} is not one of {', '.join(COMPARISONS)}")
        elif isinstance(limit, bool) or not isinstance(limit, int | float):
            problems.append(f"measure.{name}.{kind} is not a number")
        else:
            limits.append((kind, float(limit)))
    return (Bound(name, tuple(limits)) if limits and not problems else None), problems


def _commands(run: object, problems: list[str], key: str = "run") -> tuple[str, ...]:
    """`run` as its commands: one string is one command, anything else not a list is wrong."""
    if isinstance(run, str):
        run = [run]
    if not isinstance(run, list) or not run or not all(isinstance(c, str) and c for c in run):
        problems.append(f"{key} is not a list of commands")
        return ()
    return tuple(run)


def _bounds(measures: object, problems: list[str]) -> tuple[Bound, ...]:
    """Every `[measure.<name>]` table as its `Bound`; none at all is a problem."""
    if not isinstance(measures, dict) or not measures:
        problems.append("no [measure.<name>] table: a pass needs a condition with numbers")
        return ()
    bounds: list[Bound] = []
    for name, raw in measures.items():
        bound, wrong = _bound(name, raw)
        problems.extend(wrong)
        if bound is not None:
            bounds.append(bound)
    return tuple(bounds)


def _timeout(timeout: object, problems: list[str]) -> float:
    """Each command's bound in seconds, capped at `MAX_TIMEOUT`."""
    if isinstance(timeout, bool) or not isinstance(timeout, int | float) or timeout <= 0:
        problems.append("timeout is not a positive number of seconds")
        return DEFAULT_TIMEOUT
    return min(float(timeout), MAX_TIMEOUT)


def _case(named: str, bounds: Iterable[Bound], problems: list[str]) -> str:
    """The measure that counts the owner's case. It must have a least count and nothing
    else: under a `max`, falling short would not mean the case has yet to happen."""
    kinds = {kind for bound in bounds if bound.name == named for kind, _limit in bound.limits}
    if named and (not kinds or kinds - {"min", "above"}):
        problems.append(f"case {named!r} is not a [measure.<name>] bounded by min or above alone")
    return named


def _case_days(days: object, problems: list[str]) -> float:
    """How many days the case may take, capped at `MAX_CASE_DAYS`: a wait must end."""
    if isinstance(days, bool) or not isinstance(days, int | float) or not days > 0:
        problems.append("case_days is not a positive number of days")
        return CASE_DEADLINE.days
    return min(days, MAX_CASE_DAYS)


def parse(ident: str, text: str) -> Check:
    """`text` as the check `ident`. Total: what is wrong is listed in `problems`."""
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    problems = [] if ID.match(ident) else [f"{ident!r} is not a check id (a lowercase slug)"]
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        return Check(ident, digest=digest, text=text, problems=(*problems, f"not TOML: {exc}"))

    def words(key: str) -> str:
        value = data.get(key, "")
        if not isinstance(value, str):
            problems.append(f"{key} is not a string")
            return ""
        return value.strip()

    request, symptom, asked, on = words("request"), words("symptom"), words("asked"), words("on")
    if not request:
        problems.append("no request: the owner's words are what the check is held to")
    bounds = _bounds(data.get("measure", {}), problems)
    return Check(
        id=ident,
        request=request,
        symptom=symptom,
        asked=asked,
        run=_commands(data.get("run", []), problems),
        bounds=bounds,
        case=_case(words("case"), bounds, problems),
        case_days=_case_days(data.get("case_days", CASE_DEADLINE.days), problems),
        on=on,
        timeout=_timeout(data.get("timeout", DEFAULT_TIMEOUT), problems),
        owner_switch=(
            _commands(data["owner_switch"], problems, "owner_switch")
            if "owner_switch" in data
            else ()
        ),
        needs=_commands(data["needs"], problems, "needs") if "needs" in data else (),
        digest=digest,
        text=text,
        problems=tuple(problems),
    )


def finding_id(project: str, ident: str) -> str:
    """The id a failing check is red under, in the runtime health result."""
    return f"health::check::{project}::{ident}"


def checks_at(git: Git, ref: str) -> list[Check]:
    """Every `checks/*.toml` at `ref`, parsed; none when the folder is not there."""
    listed = git("ls-tree", "--name-only", f"{ref}:{CHECKS_DIR}")
    if getattr(listed, "returncode", 1) != 0:
        return []
    found = []
    for name in str(getattr(listed, "stdout", "") or "").split():
        if not name.endswith(".toml"):
            continue
        shown = git("show", f"{ref}:{CHECKS_DIR}/{name}")
        if getattr(shown, "returncode", 1) != 0:
            continue
        found.append(parse(name.removesuffix(".toml"), str(getattr(shown, "stdout", "") or "")))
    return found


def runs_here(check: Check, host: str) -> bool:
    """Whether this machine measures `check`: every machine unless it names one."""
    return not check.on or check.on.lower() == host.lower()


# --- measuring -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Measurement:
    """What one run of a check's commands measured, judged against its bounds."""

    passed: bool
    values: dict[str, float] = field(default_factory=dict)
    lines: tuple[str, ...] = ()
    error: str = ""
    at: str = ""
    output: str = ""
    # Nothing missed but the count of the owner's case (`Check.case`). Never with `passed`.
    waiting: bool = False
    # The run stopped where ssh could not connect to the PC it reads, or missed while a
    # container it needs was down (`needs_down`). Never with `passed`.
    unreached: bool = False

    def verdict(self) -> str:
        return "PASS" if self.passed else "WAITING" if self.waiting else "FAIL"

    def summary(self) -> str:
        said = "; ".join(self.lines) or "nothing measured"
        return f"{said} -- {self.error}" if self.error else said


def readings(output: str) -> dict[str, float]:
    """Every `name = value` line in `output`; a name said twice keeps its last value."""
    found: dict[str, float] = {}
    for line in output.splitlines():
        match = READING.match(line)
        if match:
            found[match.group(1)] = float(match.group(2))
    return found


def said_unbounded(check: Check, output: str) -> list[str]:
    """Every `name = value` line of `output` that `check` bounds nothing by, as printed.

    That is what a check says for its reader: tvshell's steam-shutdown printed `delayed_by
    = syncthing.exe`, the red said only `programs_in_the_way=1`, and the fixer spent its
    session finding the name (8a6b7a02)."""
    bounded = {bound.name for bound in check.bounds}
    found = (SAID.match(line) for line in output.splitlines())
    kept = {line[1]: f"{line[1]} = {line[2]}" for line in found if line and line[1] not in bounded}
    return list(kept.values())


def judge(check: Check, values: Mapping[str, float], error: str = "", at: str = "") -> Measurement:
    """`values` against every bound of `check`. A value not measured fails its bound, and
    so does any run that stopped on an error: a missing number is never a pass. Only the
    count of the owner's case, measured and short, is `not yet` rather than a miss."""
    lines, missed, short = [], bool(error) or not check.bounds, False
    for bound in check.bounds:
        if bound.name not in values:
            lines.append(f"{bound.name} not measured (needs {bound.said()})")
            missed = True
            continue
        value = values[bound.name]
        said = "ok"
        if not bound.holds(value):
            not_yet = bound.name == check.case
            short, missed = short or not_yet, missed or not not_yet
            said = "not yet" if not_yet else "FAIL"
        lines.append(f"{bound.name}={value:g} (needs {bound.said()}) {said}")
    passed, waiting = not missed and not short, short and not missed
    return Measurement(passed, dict(values), tuple(lines), error, at, waiting=waiting)


def expand(command: str, places: Mapping[str, str]) -> str:
    """`command` with each `{place}` filled and a `~/` that starts a word made the home."""
    for name in PLACES:
        command = command.replace("{" + name + "}", places.get(name, ""))
    home = places.get("home", "")
    return re.sub(r"(^|(?<=[\s\"']))~(?=[/\\])", lambda _m: home, command) if home else command


def measure(
    check: Check,
    checkout: Path,
    work: Path,
    runner: Runner = sweep.run_bounded,
    now: Callable[[], _dt.datetime] = _dt.datetime.now,
    since: str = "",
) -> Measurement:
    """Run `check`'s commands in order, in a fresh `work` folder, and judge what they print.

    Through the shell, since a check is written as the owner would type it. The first
    command that fails stops the run and fails the check. `since` is handed to them as
    `SINCE_ENV` (`installed_at`).
    """
    began = time.time()
    text, error, unreached = _steps(check.run, check.timeout, checkout, work, runner, since)
    result = judge(check, readings(text), error, now_stamp(now()))
    if not result.passed and not unreached and (down := needs_down(check, checkout, runner, began)):
        unreached = True
        result = replace(result, waiting=False, error=f"{down}; {error}" if error else down)
    return replace(result, output=text[-OUTPUT_KEPT:], unreached=unreached)


def needs_down(check: Check, cwd: Path, runner: Runner, began: float) -> str:
    """Which container `check` needs was not up for the whole of a run that began at
    `began` (a POSIX time), "" when every one was, or it names none.

    bbb44442: ibkr_trader's database was stopped for its move to a new major, and the
    data-lake checks that read it were red, for a data-lake fixer who could do nothing. An
    engine that cannot say reads as down: `UNREACHED_DEADLINE` bounds every such hold, so
    neither a database that stays off nor a name with a typo is quiet for good."""
    if not check.needs:
        return ""
    names = ", ".join(check.needs)
    form = "{{.Name}} {{.State.Running}} {{.State.StartedAt}}"
    try:
        done = runner(["docker", "inspect", "--format", form, *check.needs], 60.0, cwd=str(cwd))
    except OSError as exc:
        return f"cannot ask docker about {names}: {exc}"
    if getattr(done, "returncode", 1) != 0:
        said = str(getattr(done, "stderr", "") or "").strip().splitlines()
        return f"docker cannot say that {names} runs: {said[-1] if said else 'no output'}"
    for line in str(getattr(done, "stdout", "") or "").splitlines():
        name, _, state = line.strip().lstrip("/").partition(" ")
        up, _, since = state.partition(" ")
        if up != "true":
            return f"{name}, which this check needs, is not running"
        started = collector_tasks.parse_created(since)
        if started is not None and started > began:
            return f"{name}, which this check needs, started only during the run"
    return ""


def installed_at(project: str, root: Path = REPO_ROOT) -> str:
    """When this machine last installed `project` cleanly, "" when it never has: what a
    check that counts events in a log counts from, so one a fix has since ended is history.
    A failed deploy leaves the build before it running, so that one's moment stands."""
    return deploy_merged.passed_before(deploy_merged.read(project, root))


def never_connected(command: str, code: int, output: str) -> bool:
    """Whether `command` is an ssh that never reached its host, or that its host never
    answered in the check's own time, so nothing was measured.

    2367be02: one `docker logs` over ssh hung for its 300 seconds on 2026-12-30, on a log
    that takes half a second, and the check was written off as a fix that failed twice. A
    host that never answers is still a fail after `UNREACHED_DEADLINE`."""
    if command.split(maxsplit=1)[:1] not in (["ssh"], ["ssh.exe"]):
        return False
    if code == sweep.TIMED_OUT:
        return bool(STOPPED_WAITING.search(output))
    return code == SSH_FAILED and bool(NEVER_CONNECTED.search(output))


def _outage_words(output: str) -> bool:
    """Whether the end of `output` says GitHub failed on its side, or the network to it did.

    Only a line about GitHub counts: a local service that times out may be the very thing
    the check is there to see."""
    last = [line for line in output.splitlines() if line.strip()][-LAST_WORDS:]
    return any(ABOUT_GITHUB.search(line) and sweep.transient(line) for line in last)


def github_away(output: str, cwd: Path, runner: Runner) -> bool:
    """Whether a step that failed was refused by GitHub for this account's rate limit, or
    met an outage of GitHub or of the network to it.

    A script that runs `gh` with `check=True` and its output captured prints only that `gh`
    exited 1. Two projects' hook-bump checks were failed for good that way (cd4d9140,
    00da2bf9), and again with the quota not spent (263478b1), so for such a step GitHub is
    asked whether a quota is spent and whether it answers at all."""
    if RATE_LIMITED.search(output) or _outage_words(output):
        return True
    if not SWALLOWED_GH.search(output):
        return False
    for question in (QUOTA_LEFT, GRAPHQL_ANSWERS):
        try:
            done = runner(list(question), 60.0, cwd=str(cwd))
        except OSError:
            return False
        if getattr(done, "returncode", 1) != 0:
            if sweep.transient(str(getattr(done, "stderr", "") or "")):
                return True
        elif "0" in str(getattr(done, "stdout", "") or "").split():
            return True
    return False


def _steps(
    commands: Iterable[str],
    timeout: float,
    checkout: Path,
    work: Path,
    runner: Runner,
    since: str = "",
) -> tuple[str, str, bool]:
    """Run `commands` in order in a fresh `work` folder: `(what they printed, why they
    stopped, whether that was out of reach: a PC ssh could not connect to, or
    `github_away`)`, the second empty when every one exited 0.

    A step that hid why its `gh` failed is run once more when GitHub answers: an outage of
    a moment is over by then, and a command that is wrong fails again."""
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    places = {
        "checkout": str(checkout),
        "deployed": str(checkout),
        "work": str(work),
        "python": sweep.console_python(),
        "home": str(Path.home()),
    }
    env = {**os.environ, "PYTHONUTF8": "1", "DEVKIT_ACCEPTANCE": "1"}
    if since:
        env[SINCE_ENV] = since

    def run(line: str) -> tuple[int, str]:
        done = runner(line, timeout, cwd=str(work), env=env, shell=True)  # noqa: S604 - a check is the project's own committed command line, reviewed like its code
        out = f"{getattr(done, 'stdout', '') or ''}{getattr(done, 'stderr', '') or ''}"
        return getattr(done, "returncode", 1), out

    output, error, unreached = [], "", False
    for step, command in enumerate(commands, 1):
        line = expand(command, places)
        code, out = run(line)
        if code != 0:
            unreached = never_connected(line, code, out) or github_away(out, work, runner)
            if not unreached and SWALLOWED_GH.search(out):
                code, out = run(line)
        output.append(f"$ {line}\n{out}")
        if code != 0:
            last = [s for s in out.splitlines() if s.strip()]
            error = f"step {step} exited {code}: {last[-1].strip() if last else 'no output'}"
            break
    return "\n".join(output), error, unreached


def switched_off(check: Check, checkout: Path, work: Path, runner: Runner) -> bool:
    """Whether the owner switched off what `check` measures, by its `owner_switch`.

    Only a switch that ran and printed `on = 0` says so. No switch, a switch that failed,
    or one that printed no `on` reads as switched on, so the check is measured as ever:
    a broken switch must never quiet a check.
    """
    if not check.owner_switch:
        return False
    text, error, _ = _steps(check.owner_switch, check.timeout, checkout, work, runner)
    return not error and readings(text).get(SWITCH_READING) == 0


# --- state ---------------------------------------------------------------------------------


@dataclass
class State:
    """Where one check stands on this machine."""

    status: str = PENDING
    digest: str = ""
    fails: int = 0
    tip: str = ""
    concluded: str = ""
    measured: dict = field(default_factory=dict)
    why: str = ""
    # When the PC the check reads was first found unreachable, until it answers again.
    unreached: str = ""
    # When a `REPORTED` check was last looked at again (`_reported`), "" before the first.
    retried: str = ""
    # When a fail was last counted: a session sent since is what makes the next one count.
    failed_at: str = ""


def check_dir(project: str, ident: str, root: Path = REPO_ROOT) -> Path:
    return root / STATE_DIR / project / ident


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def load_state(project: str, ident: str, root: Path = REPO_ROOT) -> State:
    data = _read_json(check_dir(project, ident, root) / STATE_FILE)
    known = {k: v for k, v in data.items() if k in State.__dataclass_fields__}
    state = State(**known)
    return state if state.status in STATUSES else replace(state, status=PENDING)


def save_state(project: str, ident: str, state: State, root: Path = REPO_ROOT) -> None:
    _write_json(check_dir(project, ident, root) / STATE_FILE, asdict(state))


def record_measured(project: str, ident: str, result: Measurement, root: Path = REPO_ROOT) -> Path:
    path = check_dir(project, ident, root) / MEASURED_FILE
    _write_json(path, asdict(result))
    return path


# --- judging -------------------------------------------------------------------------------

# `(title, message, attention=)`: kept in the dashboard's history, never pushed.
Notify = Callable[..., object]


def _notify(title: str, message: str, attention: bool = False) -> object:
    return notices.record("acceptance", title, message, attention=attention)


def behind_tip(checkout: Path, tip: str) -> str:
    """Why `tip` cannot be judged in `checkout` now, or "" when it can: the commands run the
    checkout's code, and the sync job moves it there."""
    done = sweep.git_for(checkout)("rev-parse", "--verify", "HEAD^{commit}")
    head = str(done.stdout or "").strip() if done.returncode == 0 else ""
    if head and head == tip:
        return ""
    return f"the checkout is at {head[:9] or 'an unreadable commit'}, not origin's tip {tip[:9]}"


# What an adoption writes besides the files its receipt lists.
RECEIPT = "DEVKIT_FILES.json"
ADOPTION_PATHS = frozenset(
    {RECEIPT, "DEVKIT_VERSION", ".pre-commit-config.yaml", ".github/workflows/pr-gate.yml"}
)
# The subject `upgrade-project.commit_message` gives an adoption, with how many files it wrote.
ADOPTED = re.compile(r"^Adopt devkit \S+ \((\d+) vendored file\(s\)\)")


def _written_by_adoptions(git: Git, judged: str, tip: str) -> set[str]:
    """The paths that only adoptions changed from `judged` to `tip`.

    An adoption also refreshes files the project owns (`upgrade-project._update_owned_files`:
    its test runner, `ruff.toml`, a ratchet), which no receipt lists, so a merge is known by
    its own count: one that changed more files than its subject says carries someone's work."""
    shape = ("--first-parent", "-m", "--name-only", "--no-renames", "--format=%x00%s")
    log = git("log", *shape, f"{judged}..{tip}")
    if log.returncode:
        return set()
    adopted: set[str] = set()
    others: set[str] = set()
    for entry in log.stdout.split("\0")[1:]:
        subject, *rest = entry.splitlines()
        paths = {path for path in rest if path}
        said = ADOPTED.match(subject)
        whole = said is not None and len(paths) == int(said[1])
        (adopted if whole else others).update(paths)
    return adopted - others


def adoption_only(checkout: Path, judged: str, tip: str) -> bool:
    """Whether all that changed from `judged` to `tip` is what a devkit adoption writes.

    Such a merge is nobody's attempt at a failed check. d2-trader's own-offers-left-out was
    reported as failed twice on 2026-12-27 with no fixer ever sent: an adoption merged
    between, and its new tip was judged as a second attempt (82be234e).
    Nor is a tip that moved and changed nothing, as a second adoption of one release leaves
    it (d2-trader #160). A file no receipt lists counts as an adoption's only where every
    merge that changed it was one (`_written_by_adoptions`). Anything
    unreadable is a no, so the tip counts as an attempt."""
    if not judged:
        return False
    git = sweep.git_for(checkout)
    changed = git("diff", "--name-only", "--no-renames", judged, tip)
    if changed.returncode:
        return False
    left = set(changed.stdout.splitlines()) - _written_by_adoptions(git, judged, tip)
    if not left:
        return True
    receipt = git("show", f"{tip}:{RECEIPT}")
    if receipt.returncode:
        return False
    try:
        vendored = set(json.loads(receipt.stdout)["files"])
    except (ValueError, KeyError, TypeError):
        return False
    return left <= vendored | ADOPTION_PATHS


def fixer_sent(root: Path, finding: str, since: str = "") -> bool:
    """Whether this PC's dispatch ledger has a live session sent at `finding`, at or after
    the local time `since` when given. `root` is the devkit checkout.

    ibkr_trader's questrade-every-pc failed on 2026-12-29 with this PC's login gone, two
    unrelated merges landed within the half hour, and it was written off as failed twice
    with no fixer ever sent."""
    boxes = projects_root.projects_root(root) / projects_root.BOXES_DIR_NAME
    ledger = fix_ledger.read_ledger(boxes / fix_ledger.LEDGER_NAME)
    return fix_ledger.sent_at_finding(ledger, finding, _time(since))


@dataclass(frozen=True)
class Seams:
    """What one health run's acceptance step reaches outside itself."""

    root: Path = REPO_ROOT
    runner: Runner = sweep.run_bounded
    notify: Notify = _notify
    now: Callable[[], _dt.datetime] = _dt.datetime.now
    host: str = field(default_factory=socket.gethostname)
    # `(checkout, tip)`: why that tip cannot be judged there, "" when it can.
    behind: Callable[[Path, str], str] = behind_tip
    # `(checkout, judged, tip)`: whether only a devkit adoption lies between the two.
    adopted: Callable[[Path, str, str], bool] = adoption_only
    # `(devkit checkout, finding id, local time)`: whether a session was sent at it since.
    sent: Callable[[Path, str, str], bool] = fixer_sent
    # Whether this PC sends fixers. Where it does not, only the harness ledger reaches one.
    dispatches: Callable[[Path], bool] = machine_role.dispatches_beside


def owner_message(project: str, check: Check, state: State) -> tuple[str, str]:
    """`(title, message)` the owner gets when a check closes or is reported:
    the numbers, never a fixer's account."""
    numbers = "; ".join(state.measured.get("lines", [])) or "nothing measured"
    error = state.measured.get("error", "")
    if state.status == PASSED:
        title = f"{project}: fix passed its check ({check.id})"
        head = "Passed."
    elif state.status == WAITING:
        title = f"{project}: fix waits for its case ({check.id})"
        head = (
            "Not proven yet, and nothing for you to do: it is measured by itself until this "
            "has happened."
        )
    else:
        times = "once" if state.fails == 1 else f"{state.fails} times"
        title = f"{project}: fix failed its check {times} ({check.id})"
        head = f"Failed {times}. Nothing for you to do: it is on devkit's own list of defects."
    message = (
        f"{head} Asked: {check.request}\nMeasured: {numbers}"
        f"{f' ({error})' if error else ''}\n{state.why}"
    )
    return title, message.strip()


def failed_lines(project: str, check: Check, state: State, why: str) -> list[str]:
    """The red a fixer gets: its `FAILED` line, then the request and the numbers."""
    numbers = "; ".join(state.measured.get("lines", [])) or "nothing measured"
    detail = [
        f"FAILED {finding_id(project, check.id)} - {why}",
        f"  acceptance check {CHECKS_DIR}/{check.id}.toml, attempt {state.fails} of {MAX_FAILS}",
        f"  owner asked: {check.request}",
        f"  measured: {numbers}",
    ]
    if unbounded := said_unbounded(check, state.measured.get("output", "")):
        detail.append(f"  also printed: {'; '.join(unbounded)}")
    if state.tip:
        detail.append(f"  judged at {state.tip[:9]}")
    if state.measured.get("error"):
        detail.append(f"  stopped: {state.measured['error']}")
    if why == CASE_NEVER_SEEN:
        detail.append(FIND_THE_CASE)
        return detail
    detail.append(
        "  Fix the system so this check passes; never loosen the check. It is measured "
        "again once your fix is on origin's default branch and deployed. Where a "
        "command of the check's own broke before it reached what it measures, repairing that "
        "command is the fix, every bound kept, and loosens nothing. Only where "
        "the owner switched off what it measures, on purpose, give the check an "
        "owner_switch that reads that switch."
    )
    return detail


def _hold_unreached(
    project: str, check: Check, state: State, error: str, seams: Seams
) -> tuple[State, list[str]]:
    """`state` with this outage's start kept, and the line that says so while the PC has
    been unreachable for less than `UNREACHED_DEADLINE`; no line once it is a fail.

    A PC that is off says nothing about the fix. Counted as a fail, one ssh timeout took
    after-merge-trees-let-go halfway to the owner as a fix that failed twice (2026-12-24)."""
    now = seams.now()
    state = replace(state, unreached=state.unreached or now_stamp(now))
    since = _time(state.unreached)
    if since is None or now - since >= UNREACHED_DEADLINE:
        return state, []
    said = (
        f"acceptance {project}/{check.id}: not measured, what it reads is out of reach since "
        f"{state.unreached} -- {error}"
    )
    print(said, flush=True)
    return state, [said]


def _close(
    project: str, check: Check, state: State, status: str, seams: Seams
) -> tuple[State, list[str]]:
    """`check` passed, or began its wait for the owner's case; the owner is told either."""
    state = replace(state, status=status, why="")
    seams.notify(*owner_message(project, check, state))
    lines = state.measured.get("lines")
    print(f"acceptance {project}/{check.id}: {status.upper()} -- {lines}", flush=True)
    return state, []


def _fail(
    project: str, check: Check, state: State, why: str, seams: Seams
) -> tuple[State, list[str]]:
    """A fail of `check`: a red for its fixer, or `REPORTED` at `MAX_FAILS`, or at once on a
    PC that sends no fixers. A fail after the first counts only once a session has been sent
    at the one before (`fixer_sent`): a merge alone is nobody's attempt."""
    state = replace(state, why=why)
    sends = seams.dispatches(seams.root)
    finding = finding_id(project, check.id)
    if state.fails and sends and not seams.sent(seams.root, finding, state.failed_at):
        state = replace(state, status=FAILED)
        return state, failed_lines(project, check, state, why)
    state = replace(state, fails=state.fails + 1, failed_at=now_stamp(seams.now()))
    if state.fails >= MAX_FAILS or not sends:
        # Stamped here too: a wait that ends in a fail began at the `concluded` it carries.
        state = replace(state, status=REPORTED, concluded=now_stamp(seams.now()), retried="")
        seams.notify(*owner_message(project, check, state))
        print(f"acceptance {project}/{check.id}: reported -- {why}", flush=True)
        return state, []
    state = replace(state, status=FAILED)
    return state, failed_lines(project, check, state, why)


def _remeasure(
    project: str, check: Check, state: State, tip: str, result: Measurement, seams: Seams
) -> tuple[State, list[str]]:
    """Read `result` for a check that passed, and is now an end-to-end test, or one waiting
    for the owner's case."""
    state = replace(state, measured=asdict(result))
    if state.status == PASSED:
        if result.passed or result.waiting:
            return state, []
        # Measured at this run's tip, not at the one it passed at.
        again = replace(state, tip=tip)
        return state, failed_lines(project, check, again, "a passed check fails again")
    if result.passed:
        return _close(project, check, state, PASSED, seams)
    # A fail goes to a fixer at this tip, so only a miss past it is a second one.
    if not result.waiting:
        return _fail(project, check, replace(state, tip=tip), MISSED, seams)
    since = _time(state.concluded)
    if since is not None and seams.now() - since >= _dt.timedelta(days=check.case_days):
        return _fail(project, check, replace(state, tip=tip), CASE_NEVER_SEEN, seams)
    said = f"acceptance {project}/{check.id}: waiting for its case -- {result.summary()}"
    print(said, flush=True)
    return state, [said]


def _measured(project: str, check: Check, checkout: Path, seams: Seams) -> Measurement:
    """One measurement of `check`, recorded."""
    work = check_dir(project, check.id, seams.root) / WORK_DIR
    since = installed_at(project, seams.root)
    result = measure(check, checkout, work, seams.runner, seams.now, since)
    record_measured(project, check.id, result, seams.root)
    return result


def closes(result: Measurement, state: State) -> bool:
    """Whether `result` ends the fail `state` holds with no commit since: what broke can be
    put right without a merge, as a deploy a fixer installs over SSH is (5a96047f). A case
    never seen is ended only by seeing it, or its wait would begin again for good."""
    return result.passed or (result.waiting and state.why != CASE_NEVER_SEEN)


def _settle(
    project: str, check: Check, state: State, tip: str, result: Measurement, seams: Seams
) -> tuple[State, list[str]]:
    """Close `check` on `result`, or count a fail, judged at `tip`."""
    # A state written before `failed_at` was kept: its fail was at `concluded`.
    state = replace(state, failed_at=state.failed_at or state.concluded)
    state = replace(state, tip=tip, measured=asdict(result), concluded=now_stamp(seams.now()))
    if result.passed or result.waiting:
        return _close(project, check, state, PASSED if result.passed else WAITING, seams)
    return _fail(project, check, state, MISSED, seams)


def _reported(
    project: str, checkout: Path, check: Check, state: State, tip: str, seams: Seams
) -> State:
    """A reported check, looked at again once every `REPORTED_RETRY`: closed when its numbers
    pass now, else as it was, stamped `retried`, which is what has `fix_checks.py` file it
    again after a fix that did not hold."""
    now = seams.now()
    since = _time(state.retried or state.concluded)
    if since is not None and now - since < REPORTED_RETRY:
        return state
    result = _measured(project, check, checkout, seams)
    if result.unreached:
        return state  # nothing was looked at, so the next run asks again
    state = replace(state, retried=now_stamp(now))
    if not closes(result, state):
        return state
    return _settle(project, check, replace(state, fails=0), tip, result, seams)[0]


def tend(
    project: str, checkout: Path, check: Check, tip: str, seams: Seams
) -> tuple[State, list[str]]:
    """Move one check on by one health run: `(its state now, its output lines)`, where a
    `FAILED` line among them is a red for the project's fixer."""
    if check.problems:
        line = f"FAILED {finding_id(project, check.id)} - check file unusable: {check.problems[0]}"
        rest = [f"  {problem}" for problem in check.problems[1:]]
        return load_state(project, check.id, seams.root), [line, *rest]
    state = load_state(project, check.id, seams.root)
    if state.status == REPORTED:
        finding = finding_id(project, check.id)
        if state.digest != check.digest:
            state = replace(state, fails=0)  # its fix, judged as `reopen` would have it
        elif seams.dispatches(seams.root) and not seams.sent(seams.root, finding, ""):
            # Written off with nobody ever sent at it from here, so its first fixer is owed.
            state = replace(state, status=FAILED, fails=1)
        else:
            return _reported(project, checkout, check, state, tip, seams), []
    if state.digest != check.digest:
        # New, or edited since it was judged, so a pass under the old text does not carry
        # over. The fail count does.
        state = replace(state, status=PENDING, digest=check.digest, tip="")
    work = check_dir(project, check.id, seams.root) / WORK_DIR
    if switched_off(check, checkout, work, seams.runner):
        # The owner turned off what this check measures, on purpose: nothing for a fixer
        # to do until they turn it back on.
        said = f"acceptance {project}/{check.id}: switched off by the owner -- not measured"
        print(said, flush=True)
        return state, [said]
    if state.status == FAILED and (tip == state.tip or seams.adopted(checkout, state.tip, tip)):
        result = _measured(project, check, checkout, seams)
        if closes(result, state):
            return _settle(project, check, state, tip, result, seams)
        return state, failed_lines(project, check, state, state.why)
    if state.status in (PENDING, FAILED) and (behind := seams.behind(checkout, tip)):
        print(f"acceptance {project}/{check.id}: not measured: {behind}", flush=True)
        return replace(state, status=PENDING, why=f"not measured: {behind}"), []
    return _judge_at(project, checkout, check, state, tip, seams)


def _judge_at(
    project: str, checkout: Path, check: Check, state: State, tip: str, seams: Seams
) -> tuple[State, list[str]]:
    """Measure `check` at `tip` and act on the numbers, or hold it while what it reads is
    out of reach."""
    result = _measured(project, check, checkout, seams)
    if result.unreached:
        state, held = _hold_unreached(project, check, state, result.error, seams)
        if held:
            return state, held
    else:
        state = replace(state, unreached="")
    if state.status in (PASSED, WAITING):
        return _remeasure(project, check, state, tip, result, seams)
    return _settle(project, check, state, tip, result, seams)


def checks_here(git: Git, ref: str, host: str, *, pinned_only: bool = False) -> list[Check]:
    """The checks at `ref` this machine measures: a check another machine measures is
    passed over. With `pinned_only`, so is one that names no machine: on a PC that is
    not the project's, only a check whose `on` names it is this PC's to measure."""
    return [
        check
        for check in checks_at(git, ref)
        if runs_here(check, host) and (check.on or not pinned_only)
    ]


def tend_project(
    project: str, checkout: Path, git: Git, ref: str, tip: str, seams: Seams
) -> tuple[bool, list[str]]:
    """Every check `project` carries at `ref` that runs here: `(whether it has any, the
    output lines)`."""
    return tend_checks(project, checkout, checks_here(git, ref, seams.host), tip, seams)


def tend_checks(
    project: str, checkout: Path, found: list[Check], tip: str, seams: Seams
) -> tuple[bool, list[str]]:
    """Each of `found` tended: `(whether there was any, the output lines)`."""
    lines: list[str] = []
    for check in found:
        state, said = tend(project, checkout, check, tip, seams)
        save_state(project, check.id, state, seams.root)
        lines.extend(said)
    return bool(found), lines


# --- the commands --------------------------------------------------------------------------


def _checkout(project: str, root: Path) -> Path:
    return projects_root.projects_root(root) / project


def check_on_origin(project: str, ident: str, root: Path = REPO_ROOT) -> tuple[Path, Check]:
    """The check as origin's default branch has it, and the checkout it is read from.

    Refused while that checkout is not at origin's tip: its commands run the checkout's
    code, so a checkout still on an older commit measures code the check was not written
    against, and such a run was judged as the fix's fail (photolab, d8dde0d1).
    """
    checkout = _checkout(project, root)
    git = sweep.git_for(checkout)
    base = tb.detect_default_branch(git, fallback="main")
    for check in checks_at(git, f"origin/{base}"):
        if check.id == ident:
            behind = off_tip(git, base)
            if behind:
                raise SystemExit(f"acceptance: {project}: {behind}")
            return checkout, check
    raise SystemExit(f"acceptance: {project} has no {CHECKS_DIR}/{ident}.toml on origin/{base}")


def off_tip(git: Git, base: str) -> str:
    """Why the checkout is not at `origin/<base>`'s tip, or "" when it is. An unreadable
    commit on either side is not at the tip: never measure a tree nobody can name."""
    shas = []
    for ref in ("HEAD", f"origin/{base}"):
        done = git("rev-parse", "--verify", f"{ref}^{{commit}}")
        sha = str(getattr(done, "stdout", "") or "").strip()
        shas.append(sha if getattr(done, "returncode", 1) == 0 and sha else "")
    head, tip = shas
    if head and head == tip:
        return ""
    return (
        f"the checkout is at {head[:9] or 'an unreadable commit'}, not origin/{base} "
        f"{tip[:9] or '(unreadable)'}: nothing measured or recorded. {OFF_TIP_RETRY}"
    )


# What to do with that refusal.
OFF_TIP_RETRY = (
    "The checkout has not reached the tip yet; run the measure again in a minute or two, "
    "and judge nothing from this run."
)


def check_in_tree(tree: Path, ident: str) -> tuple[Path, Check]:
    """The check as the files in `tree` have it, committed or not, and that tree."""
    path = tree.resolve() / CHECKS_DIR / f"{ident}.toml"
    try:
        return tree.resolve(), parse(ident, path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise SystemExit(f"acceptance: cannot read {path}: {exc}") from exc


def reading_installed(check: Check, deployed: Path) -> Check:
    """`check` with `{deployed}` filled in its `run`, for a tree that is not what is installed.

    data-lake's check read `{checkout}/logs/lake-dashboard-rounds.log`, which only the
    deployed dashboard writes: measured in a fixer's worktree it raised
    `FileNotFoundError`, and the fixer copied the log in by hand (1c5032c4)."""
    return replace(check, run=tuple(c.replace("{deployed}", str(deployed)) for c in check.run))


def cmd_measure(args: argparse.Namespace) -> int:
    """A measurement at origin's tip, or with `--checkout` a fixer's, of its own worktree.

    A fixer's is printed and never recorded: a tree nobody merged is not what the owner is
    running (f3c2b614). Neither closes a request, which only the health run does.
    """
    if args.checkout:
        checkout, check = check_in_tree(Path(args.checkout), args.id)
        check = reading_installed(check, _checkout(args.project, REPO_ROOT))
    else:
        checkout, check = check_on_origin(args.project, args.id)
    if check.problems:
        print(f"the check cannot run: {'; '.join(check.problems)}")
        return 2
    work = check_dir(args.project, args.id) / (TREE_WORK_DIR if args.checkout else WORK_DIR)
    result = measure(check, checkout, work, since=installed_at(args.project))
    if not args.checkout:
        record_measured(args.project, args.id, result)
    print(result.output)
    print(f"\n{result.verdict()}: {result.summary()}")
    return {"PASS": 0, "WAITING": 3}.get(result.verdict(), 1)


def cmd_list(_args: argparse.Namespace) -> int:
    base = REPO_ROOT / STATE_DIR
    for path in sorted(base.glob(f"*/*/{STATE_FILE}")) if base.is_dir() else []:
        project, ident = path.parent.parent.name, path.parent.name
        state = load_state(project, ident)
        numbers = "; ".join(state.measured.get("lines", []))
        said = f"{project}/{ident}: {state.status} (fails {state.fails}) {numbers} {state.why}"
        print(said.rstrip())
    return 0


def cmd_reopen(args: argparse.Namespace) -> int:
    """Judged anew after a report, with a fresh count."""
    state = load_state(args.project, args.id)
    save_state(args.project, args.id, replace(state, status=PENDING, fails=0, digest=""))
    print(f"{args.project}/{args.id}: reopened; the next health run measures it")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name, helped in (
        ("measure", "run a check's commands here and record the numbers"),
        ("reopen", "have a reported check judged anew, with a fresh count"),
    ):
        verb = sub.add_parser(name, help=helped)
        verb.add_argument("project")
        verb.add_argument("id")
        if name == "measure":
            verb.add_argument(
                "--checkout",
                metavar="TREE",
                help="measure this worktree and its own copy of the check, recording nothing; "
                "{deployed} still names the project's main checkout",
            )
    sub.add_parser("list", help="every check on this machine and where it stands")
    return parser


COMMANDS: dict[str, Callable[[argparse.Namespace], int]] = {
    "measure": cmd_measure,
    "list": cmd_list,
    "reopen": cmd_reopen,
}


def main(argv: Iterable[str] | None = None) -> int:
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    return COMMANDS[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
