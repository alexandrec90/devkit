#!/usr/bin/env python3
"""The after-merge queue's decisions: what a task file says, and whether it is due here.

Nothing may depend on the operator remembering. A session that needs something to happen
later -- a rebuild, a command, a step on the other PC -- commits `.devkit-queue/<name>.toml`
in the PR that needs it, and `after-merge-pass.py` does the rest on whichever PC gets
there. It is a queue, not a change to merging, so it works for a gated project and a
direct one alike. The file is the task:

    when = "green"          # or merged, released, pr:<repo>#<n>, task:<name>, task:<repo>/<name>,
                            # adopted:<devkit commit>, env:<NAME>,
                            # after:<ISO 8601 time with its UTC offset>,
                            # inside:/outside:<HH:MM>-<HH:MM> <zone> [<days>] (`queue_window`)
    on = "any"             # or every-machine, docker, or a hostname
    run = "<command>"       # or agent = "<prompt>", or elevated = "<verb>": exactly one

**A task is its path and the commit that added it.** That hash is its id (`task_id`), so
the same bytes queued again later are a new task, two files alike are two tasks, and a
fixer rewriting a file's whitespace is no task at all. An edit changes what an unfinished
task does and never runs a finished one again: to run something again, add a new file. A
revert removes the file and the task with it, and a revert that brings a removed file back
brings back that task, finished or not, rather than a new one
(`after_merge_board.adding_commit`). A PR that never merged has no file on the default
branch, so its task never existed. A fix-pass revert's `reland-<sha>` task is finished once
the default branch holds a commit whose `Reland-of:` names that sha (`relanded`), however
its own session went.

**A malformed file becomes an agent task saying so.** The operator will never look, so
parsing cannot end in a dropped file: `parse` is total, and anything it cannot read,
anything else sitting in the directory included, is due at once on any machine, with a
prompt quoting the file and what is wrong with it. One exception: a `<word>:` condition
whose word this copy does not know is a newer devkit's, judged by an older pass, so it
waits rather than failing (`unknown_word`), and a late wait sends an agent saying so.

**A task is open, handed, done or failed, and only done means finished.** Those states are
refs on GitHub, so every PC reads the same one (`Marks`). A command that passed is done.
Handed to a session or the elevated worker, a task is handed, not done: done comes when
the session has shipped or the worker has taken the request. A session that died offers
the task again, up to `MAX_ATTEMPTS`, and then it is failed, which is filed and stays
visible and in the repo. A dependency needs a success (`is_success`), and the tidy counts
done alone (`removable`).

**Nothing waits forever.** A task nobody took for `UNCLAIMED_AFTER_DAYS` because its host
never came or no PC has docker becomes an agent task on whichever PC is awake (`judge`,
`rerouted`), told why. A condition that has not come true by then sends an agent too, at
most that often, but uses nothing up: the task still runs when its condition does
(`noted`). A handed task whose PC has gone quiet that long is offered to another.

**The clock conditions are a moment and a window.** Without them the only way to wait
for a time was to re-queue with `when = "merged"`, a session and a PR each time a merge
fired it early (ibkr_trader, 39940185 and 7cc17daf). `after:2026-11-12T16:05-05:00`
names the first moment a task may run, once: the offset is required, since a bare clock
time means a different moment on each PC that reads it, and a time not yet come is a
wait and never "late", since nothing is overdue before its own time (`_unmet`). A window
that recurs, `outside:09:30-16:00 UTC-05:00 mon-fri`, is `queue_window`'s, and is never
late either; a PC that is off whenever it opens hands the task to a session (`_closed`).

**`adopted:` waits for this project's vendored copy to hold a devkit commit.** Work that
needs a vendored change is blocked until a release carries it and the project pulls that
release, neither of which is a merge or a moment anyone can name (ibkr_trader's re-land
of 29216e4, edbd9812). It holds once `DEVKIT_VERSION` on the project's default branch is
that commit or a descendant of it.

**`env:` waits for a variable only a person sets on each PC**, such as the ntfy topic
(`devkit_notify.TOPIC_ENV`). It holds once this user has it set on the PC judging it. An
agent cannot set it, so a late wait sends none: after `UNCLAIMED_AFTER_DAYS` the pass
files the person's step instead (`setting_step`). Without it a task that needed the topic
spent its three sessions finding it unset and failed for good (d2-trader, 1239fda7).

**`green` is the `green` branch, wherever it exists.** The post-merge job keeps one in
every project, gated or direct, and a commit is green once that branch has reached it.
A project may not have the branch yet. There a gated project reads `green` as `merged`,
since every commit of its default branch passed the gate before it merged and nothing
should stall before adoption, and a direct project waits, since merging there consulted
no gate. The runner hands `judge` that answer through `Facts.green`.

Everything here is pure: git, `gh` and the clock arrive as arguments. Tested in
`tests/test_after_merge.py` and `tests/test_after_merge_lifecycle.py`.
"""

from __future__ import annotations

import hashlib
import re
import sys
import tomllib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "hooks"))
import detached
import elevated_request
import harness_events
import owner_presence
import queue_window
import sweep

QUEUE_DIR = ".devkit-queue"
# Hex digits of the hash that names a task.
ID_LENGTH = 12

GREEN = "green"
MERGED = "merged"
RELEASED = "released"
ANY = "any"
EVERY_MACHINE = "every-machine"
DOCKER = "docker"

RUN = "run"
AGENT = "agent"
ELEVATED = "elevated"
KINDS = (RUN, AGENT, ELEVATED)
FIELDS = frozenset({"when", "on", *KINDS})

# The verbs the elevated worker takes, and the folder it reads requests from, as
# `elevated_request.py` spells them. One verb on purpose: nothing else justifies running
# as admin, so any other asked for is a malformed task, and an agent handles it some other
# way.
ELEVATED_VERBS = elevated_request.VERBS
ELEVATED_SPOOL = elevated_request.SPOOL
REQUEST_SUFFIX = elevated_request.REQUEST_SUFFIX

# The project's delivery flow, off its `.devkit.toml`, and the label a PR of its needs.
DIRECT = "direct"
GATED = "gated"
LABELS = {DIRECT: "merge-now", GATED: "automerge"}

# How long a task may sit with nobody taking it before an agent is sent at it instead, a
# due task unstarted before it is filed, and a handed task on a silent PC before another
# may take it.
UNCLAIMED_AFTER_DAYS = 3
DAY_SECONDS = 86_400.0
UNCLAIMED_SECONDS = UNCLAIMED_AFTER_DAYS * DAY_SECONDS
# Why a task whose window this PC slept through goes to a session outside it (`_closed`).
MISSED_WINDOW = (
    "it waits for when = {when}, and in {days} days or more this PC was off or asleep every "
    "time that was true, so it would never run here. Those hours protect something: read the "
    "file for what, and do the task now only where that holds now too, as with nobody using "
    "what it stops. Where it does not, queue it again under a new name with hours this PC is "
    "on for, and say so"
)
# How many sessions a task gets before it is failed: the first, and two more for a session
# that died of something other than the task.
MAX_ATTEMPTS = 3

# How a finished task's done ref says it finished: its command passed, its session
# shipped, or the worker took its request. Nothing else is a success, so a dependency
# reads the word rather than the ref's existence.
PASSED = "passed"
SHIPPED = "shipped"
CONSUMED = "consumed"
SUCCESSES = frozenset({PASSED, SHIPPED, CONSUMED})

# What the stamp in a tree a queued session runs in starts with: `fix_loop` leaves those
# trees to the queue, whose attempts are not the dispatch ledger's.
SESSION_KEY = "after-merge:"

PR_WHEN = re.compile(r"pr:(?P<repo>[\w.-]+(?:/[\w.-]+)?)#(?P<number>[1-9]\d*)$")
TASK_WHEN = re.compile(r"task:(?:(?P<repo>[\w.-]+)/)?(?P<name>[\w.-]+)$")
ADOPTED_WHEN = re.compile(r"adopted:(?P<commit>[0-9a-f]{7,40})$")
# True once this user has the variable set on the machine judging it. Only a person sets
# one (a topic, a key), so a wait on it never sends an agent: three sessions at d2-trader's
# `devkit-notify-1202` each found `DEVKIT_NTFY_TOPIC` unset and stopped (1239fda7).
ENV_WHEN = re.compile(r"env:(?P<name>[A-Za-z_]\w*)$")
AFTER = "after:"
# A `<word>:` condition, and the words this copy knows. One spelled so but unknown here is a
# condition a newer devkit added, which an older pass is judging: it waits, and is never
# malformed, or that pass burns a task its own next release would have run. d2-trader's
# `devkit-notify-1218` (`env:`, #1136) was judged the day `env:` merged and failed for
# good (23e62622).
CONDITION_WORD = re.compile(r"(?P<word>[a-z][a-z-]*):")
KNOWN_WORDS = frozenset({"pr", "task", "adopted", "env", "after", "inside", "outside"})
HOSTNAME = re.compile(r"[A-Za-z0-9][\w.-]*$")
TASK_NAME = re.compile(r"[A-Za-z0-9][\w.-]*$")
# A fix-pass revert's task (`fix_revert.Commit.task`) and the trailer its re-land carries.
# A suffix after the sha is a re-queued copy (`reland-c614d87-retry-1208`): the same work.
RELAND_TASK = re.compile(r"reland-([0-9a-fA-F]{7,40})(?:-[\w.-]+)?$")
RELAND_OF = "Reland-of:"
RELAND_TRAILER = re.compile(r"^Reland-of:\s*([0-9a-fA-F]{7,40})\s*$", re.M)
HANDED_SUBJECT = re.compile(r"(?P<word>handed|offered) \S+ by (?P<host>\S+): attempt (?P<n>\d+)$")

# What `judge` can say of a task on this machine.
DONE = "done"
FAILED = "failed"
HANDED = "handed"  # with a session or worker of this machine's, so this machine reads it back
TAKE = "take"
REROUTE = "reroute"  # past its time on a machine that will not come: an agent takes it
NOTE = "note"  # its condition is late: an agent looks, and the task stays as it is
WAIT = "wait"
# A wait on a variable only a person sets (`ENV_WHEN`): clocked, and filed as their step.
UNSET = "unset"


def task_id(path: str, added: str) -> str:
    """The id of the task `path` holds since commit `added` added it."""
    return hashlib.sha256(f"{path}\0{added}".encode()).hexdigest()[:ID_LENGTH]


def relands_named(messages: str) -> frozenset[str]:
    """Every sha a `Reland-of:` trailer names in `messages`, lowercased."""
    return frozenset(sha.lower() for sha in RELAND_TRAILER.findall(str(messages)))


def relanded(task: Task, landed: Iterable[str]) -> bool:
    """Whether `task` is a revert's `reland-<sha>` and the default branch already holds a
    commit re-landing that sha. Its work is in, however the task's own session went: a
    second session at it lands it twice (agent-terminal's `reland-894ba8c`, after #85)."""
    short = reland_sha(task)
    return bool(short) and any(sha.startswith(short) for sha in landed)


def reland_sha(task: Task) -> str:
    """The reverted commit a `reland-<sha>[-<suffix>]` task names, lowercased; "" else."""
    found = RELAND_TASK.match(task.name)
    return found.group(1).lower() if found else ""


def work_back(added: Iterable[str], present: Iterable[str]) -> bool:
    """Whether every file the reverted commit added is on the default branch again: its
    revert deleted them, so something re-landed that work, trailer or not. sports_betting's
    #144 re-added all of c614d87's files with no `Reland-of:`, and the queue still sent a
    session to cherry-pick it, which conflicted add/add (ledger c23321ee). A commit that
    added nothing cannot be judged this way: False."""
    wanted = set(added)
    return bool(wanted) and wanted <= set(present)


@dataclass(frozen=True)
class Task:
    """One file of the queue. `id` is `task_id`; `commit` and `added` are the commit of the
    default branch that added the file, and when."""

    project: str
    path: str
    id: str
    when: str = GREEN
    on: str = ANY
    run: str = ""
    agent: str = ""
    elevated: str = ""
    malformed: str = ""  # what is wrong with the file; "" for one that parsed
    commit: str = ""
    added: float = 0.0

    @property
    def name(self) -> str:
        return PurePosixPath(self.path).stem

    @property
    def kind(self) -> str:
        return RUN if self.run else ELEVATED if self.elevated else AGENT


@dataclass(frozen=True)
class Handed:
    """A task with a session or the worker. `open` is one offered again: `attempts` spent,
    nobody on it. `at` is when that was last said."""

    host: str
    attempts: int
    at: float
    open: bool = False


@dataclass(frozen=True)
class Marks:
    """What a project's `refs/devkit/*` say of its tasks, keyed as `done_key` keys them;
    `rerouted` by id, with when an agent was last sent at a late condition."""

    done: frozenset[str] = frozenset()
    handed: Mapping[str, Handed] = field(default_factory=dict)
    failed: frozenset[str] = frozenset()
    rerouted: Mapping[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class Facts:
    """What a condition is judged against, injected. `done` answers for a task of any
    project, by `(project, name)`; each answer may be slow, so nothing asks it twice for
    a task it can already rule on."""

    host: str
    docker: bool = False
    green: Callable[[str], bool] = lambda commit: False
    released: Callable[[str], bool] = lambda commit: False
    merged: Callable[[str, int], bool] = lambda repo, number: False
    done: Callable[[str, str], bool] = lambda project, name: False
    adopted: Callable[[str], bool] = lambda commit: False
    # Whether this user has the variable set on this machine (`ENV_WHEN`).
    env: Callable[[str], bool] = lambda name: False
    # Whether a machine is on the tailnet now: True, False, or None when nothing can say.
    # Asked only of a task about to be rerouted, to word why its machine never took it.
    online: Callable[[str], bool | None] = lambda host: None


@dataclass(frozen=True)
class Verdict:
    action: str
    why: str = ""


class _Malformed(ValueError):
    """Why a file is not a task, in words its fixer can act on."""


# --- the file ------------------------------------------------------------------------------


def parse(project: str, path: str, identity: str, text: str) -> Task:
    """The task `path` holds, as `identity` (`task_id`). Total: a file that is not one comes
    back as the agent task that says so."""
    try:
        return _strict(project, path, identity, text)
    except _Malformed as why:
        return malformed(project, path, identity, str(why), text)


def malformed(project: str, path: str, identity: str, why: str, text: str) -> Task:
    """The agent task standing in for a file that could not be read, due now, anywhere."""
    prompt = (
        f"{path} in {project} is not a valid after-merge task, so nothing ran: {why}. "
        f"Its contents were: {text[:1500]} -- "
        "Work out what it was meant to do from the file and the commit that added it, then "
        "do that. If it has to run later instead, add a new corrected file under another "
        "name and remove this one: an edit to this file is not a new task."
    )
    return Task(project, path, identity, when=MERGED, agent=prompt, malformed=why)


def _strict(project: str, path: str, identity: str, text: str) -> Task:
    where = PurePosixPath(path)
    if str(where.parent) != QUEUE_DIR or where.suffix != ".toml":
        raise _Malformed(f"only {QUEUE_DIR}/<name>.toml is read, and this is {path}")
    if not TASK_NAME.match(where.stem):
        raise _Malformed(f"{where.stem!r} is not a task name")
    table = _table(text)
    when, on = table.get("when", GREEN), table.get("on", ANY)
    _check_when(when, where.stem)
    if on not in (ANY, EVERY_MACHINE, DOCKER) and not HOSTNAME.match(on):
        raise _Malformed(f"on = {on!r} is neither a known word nor a hostname")
    if table.get(ELEVATED, ELEVATED_VERBS[0]) not in ELEVATED_VERBS:
        raise _Malformed(
            f"elevated = {table[ELEVATED]!r} did not happen: the only elevated step there is "
            f"is {', '.join(ELEVATED_VERBS)}, so this has to be done another way"
        )
    return Task(
        project,
        path,
        identity,
        when=when,
        on=on,
        run=table.get(RUN, ""),
        agent=table.get(AGENT, ""),
        elevated=table.get(ELEVATED, ""),
    )


def _table(text: str) -> dict[str, str]:
    """`text` as a task's keys: all known, all non-empty strings, exactly one action."""
    try:
        table = tomllib.loads(text)
    except tomllib.TOMLDecodeError as why:
        raise _Malformed(f"it is not TOML: {why}") from why
    unknown = sorted(set(table) - FIELDS)
    if unknown:
        raise _Malformed(f"unknown keys: {', '.join(unknown)}")
    wrong = sorted(key for key, value in table.items() if not isinstance(value, str) or not value)
    if wrong:
        raise _Malformed(f"these must be non-empty strings: {', '.join(wrong)}")
    actions = [key for key in KINDS if key in table]
    if len(actions) != 1:
        raise _Malformed(f"it needs exactly one of run, agent, elevated, and has {len(actions)}")
    return table


def _check_when(when: str, name: str) -> None:
    if when.startswith(AFTER):
        not_before(when)
        return
    if queue_window.is_window(when):
        try:
            queue_window.parse(when)
        except ValueError as why:
            raise _Malformed(str(why)) from why
        return
    named = TASK_WHEN.match(when)
    shaped = named or PR_WHEN.match(when) or ADOPTED_WHEN.match(when) or ENV_WHEN.match(when)
    if when not in (GREEN, MERGED, RELEASED) and not shaped and not unknown_word(when):
        raise _Malformed(f"when = {when!r} is not a condition this queue knows")
    if named and not named["repo"] and named["name"] == name:
        raise _Malformed("it waits on itself")


def unknown_word(when: str) -> str:
    """The word of a `<word>:` condition this copy does not know, or "": `met` reads it as
    not yet true, so the task waits for a pass that knows it."""
    found = CONDITION_WORD.match(when)
    return found["word"] if found and found["word"] not in KNOWN_WORDS else ""


def not_before(when: str) -> float:
    """The epoch second an `after:` condition names. Raises `_Malformed` for a time that is
    not ISO 8601 or carries no UTC offset."""
    stamp = when.removeprefix(AFTER)
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError as why:
        raise _Malformed(
            f"when = {when!r} is not a time: write it as ISO 8601, after:2026-11-12T16:05-05:00"
        ) from why
    if moment.utcoffset() is None:
        raise _Malformed(
            f"when = {when!r} has no UTC offset, so each PC would read it in its own zone: "
            f"add one, as in {AFTER}{stamp}-05:00 or {AFTER}{stamp}Z"
        )
    return moment.timestamp()


def flow_of(devkit_toml: str) -> str:
    """The `[delivery] flow` a `.devkit.toml` names; anything else is today's gated flow."""
    try:
        delivery = tomllib.loads(devkit_toml).get("delivery")
    except tomllib.TOMLDecodeError:
        return GATED
    flow = delivery.get("flow") if isinstance(delivery, dict) else None
    return DIRECT if flow == DIRECT else GATED


# --- what the refs say ----------------------------------------------------------------------


def done_subject(task: Task, host: str, status: str) -> str:
    return f"done {task.project}/{task.name} by {host}: {status}"


def handed_subject(task: Task, host: str, attempt: int, offered: bool = False) -> str:
    word = "offered" if offered else "handed"
    return f"{word} {task.project}/{task.name} by {host}: attempt {attempt}"


def parse_handed(subject: str, at: float) -> Handed | None:
    """What a handed ref's subject says; None for one of any other shape."""
    found = HANDED_SUBJECT.match(subject)
    if found is None:
        return None
    return Handed(found["host"], int(found["n"]), at, found["word"] == "offered")


def status_of(subject: str) -> str:
    """The word a done ref's subject ends in."""
    return subject.rpartition(": ")[2].strip()


def is_success(status: str) -> bool:
    return status in SUCCESSES


# --- whether it is due ---------------------------------------------------------------------


def met(task: Task, facts: Facts, now: float) -> bool:
    """`task.when` holds at `now`, as far as `facts` can say. Unknown is false: try next
    cycle."""
    when = task.when
    if when == MERGED:
        return True
    if when.startswith(AFTER):
        return now >= not_before(when)
    if queue_window.is_window(when):
        return queue_window.holds(queue_window.parse(when), now)
    if when == GREEN:
        return facts.green(task.commit)
    if when == RELEASED:
        return facts.released(task.commit)
    if found := PR_WHEN.match(when):
        return facts.merged(found["repo"], int(found["number"]))
    if found := ADOPTED_WHEN.match(when):
        return facts.adopted(found["commit"])
    if found := ENV_WHEN.match(when):
        return facts.env(found["name"])
    named = TASK_WHEN.match(when)
    if named is None:
        return False
    return facts.done(named["repo"] or task.project, named["name"])


def done_key(task: Task, host: str) -> str:
    """How refs spell this task here: `<id>`, or `<id>/<host>` for one that runs once per
    machine."""
    return f"{task.id}/{host}" if task.on == EVERY_MACHINE else task.id


def is_done(task: Task, done: frozenset[str], host: str) -> bool:
    return done_key(task, host) in done


def takes(task: Task, host: str, docker: bool) -> bool:
    """`host` is a machine `task.on` names."""
    if task.on in (ANY, EVERY_MACHINE):
        return True
    if task.on == DOCKER:
        return docker
    return harness_events.host_slug(task.on) == host


def judge(task: Task, marks: Marks, facts: Facts, since: float, now: float) -> Verdict:
    """What this machine does about `task`, first seen at `since`. The order is the point:
    only a state that is over ends the question, and a task past its time goes to an
    agent whatever was holding it."""
    key = done_key(task, facts.host)
    if key in marks.done:
        return Verdict(DONE)
    if key in marks.failed:
        return Verdict(FAILED)
    held = marks.handed.get(key)
    if held is not None and not held.open:
        if held.host == facts.host:
            return Verdict(HANDED)
        if now - held.at < UNCLAIMED_SECONDS:
            return Verdict(WAIT, f"handed to {held.host}")
    overdue = now - since >= UNCLAIMED_SECONDS
    if not met(task, facts, now):
        if queue_window.is_window(task.when):
            here = takes(task, facts.host, facts.docker)
            return _closed(task, since if overdue and here else now, now)
        return _unmet(task, marks, overdue, now)
    if takes(task, facts.host, facts.docker):
        return Verdict(TAKE)
    if not overdue:
        return Verdict(WAIT, f"on = {task.on}")
    return Verdict(REROUTE, unreachable(task, facts.online))


def _closed(task: Task, since: float, now: float) -> Verdict:
    """A clock window that is closed: a wait, as it opens again by itself and no agent can
    find anything to mend. One that was open since `since` and found this PC off or asleep
    each time would never run the task here: a session was sent to ask why every three days
    and could only answer that (friction-55c266d332). So the task itself goes to a session,
    once, told what the hours were for."""
    window = queue_window.parse(task.when)
    if queue_window.opened(window, since, now):
        return Verdict(REROUTE, MISSED_WINDOW.format(when=task.when, days=UNCLAIMED_AFTER_DAYS))
    clock = queue_window.local_time(window, now)
    return Verdict(WAIT, f"when = {task.when}, and it is {clock} there")


def _unmet(task: Task, marks: Marks, overdue: bool, now: float) -> Verdict:
    """A condition not yet true: a wait, with an agent sent to look when it is late. A
    time not yet come is never late: there is nothing for an agent to find. Nor is a
    variable unset: only a person can set it, and the clock files that step."""
    last = marks.rerouted.get(task.id)
    if name := unset_variable(task):
        return Verdict(UNSET, f"when = {task.when}: {name} is not set for this user here")
    moment = task.when.startswith(AFTER)
    if overdue and not moment and (last is None or now - last >= UNCLAIMED_SECONDS):
        if word := unknown_word(task.when):
            return Verdict(
                NOTE,
                f"when = {task.when} names {word}:, a condition the devkit judging it does "
                "not know: either this PC runs a devkit older than the one the file was "
                "written for, or the word is misspelled and the file needs correcting",
            )
        return Verdict(NOTE, f"when = {task.when} has not come true")
    return Verdict(WAIT, f"when = {task.when}")


def unset_variable(task: Task) -> str:
    """The variable `task` waits for (`ENV_WHEN`), or ""."""
    found = ENV_WHEN.match(task.when)
    return found["name"] if found else ""


def setting_step(name: str, host: str) -> str:
    """The person's step a task waiting on `name` is held by on `host`."""
    return (
        f"set {name} for this user on {host}: "
        f"[Environment]::SetEnvironmentVariable('{name}', '<value>', 'User')"
    )


def unreachable(task: Task, online: Callable[[str], bool | None]) -> str:
    """Why `task` is rerouted, in words that send its agent the right way.

    A machine on the tailnet that never took a task is not off: every devkit job, the
    queue runner among them, runs with the interactive token and so only while a user is
    logged on there. On 2026-12-13 desktop-b9fc8vp answered SSH with nobody logged on,
    and the reroute that called it unreachable sent its agent the wrong way."""
    if task.on == DOCKER:
        return f"no PC with a working docker took it in {UNCLAIMED_AFTER_DAYS} days"
    waited = f"has not taken it in {UNCLAIMED_AFTER_DAYS} days"
    state = online(task.on)
    if state:
        return (
            f"it was meant for {task.on}, which is on the tailnet but {waited}: most likely "
            "nobody is logged on there, and its devkit jobs -- the queue runner, and anything "
            "else started at logon, Docker Desktop among them -- run only in a user's session. "
            "It can be reached over SSH, so what has to happen on that machine can still be "
            "done from there"
        )
    if state is False:
        return f"it was meant for {task.on}, which is off the tailnet and {waited}"
    return (
        f"it was meant for {task.on}, which {waited}: it may be off, on with nobody logged "
        "on (its devkit jobs run only in a user's session), or never seen"
    )


def rerouted(task: Task, why: str) -> Task:
    """`task` as an agent task on any machine, its id kept so its claim and done still
    count. An every-machine task stays one: each machine still owes its own run."""
    prompt = (
        f"This task was not carried out as written: {why}. What it asked: {what_it_asks(task)} "
        "Do as much of it as can be done from this machine, and if it no longer applies, "
        "say so in the intent."
    )
    on = EVERY_MACHINE if task.on == EVERY_MACHINE else ANY
    return replace(task, on=on, run="", elevated="", agent=prompt)


def noted(task: Task, why: str) -> Task:
    """The agent task a late condition sends: it uses nothing up, so `task` still stands."""
    prompt = (
        f"This task is waiting and has been for {UNCLAIMED_AFTER_DAYS} days: {why}. What it "
        f"asks, once that holds: {what_it_asks(task)} Do not carry it out: it still runs by "
        "itself when its condition comes true, and nothing you do here uses it up. Find out "
        "why the condition has not come true, and if making it true is work a session can "
        "do, do that. Otherwise say in the intent what it is waiting on."
    )
    return replace(task, on=ANY, run="", elevated="", agent=prompt)


def what_it_asks(task: Task) -> str:
    if task.run:
        return f"run this command in this project: {task.run}"
    if task.elevated:
        return (
            f"have the elevated step {task.elevated} done. An unelevated session cannot do "
            "it itself, so attempt what you can and name what is left in the blocked file."
        )
    return task.agent


def seen_key(task: Task) -> str:
    return f"{task.project}/{task.id}"


def first_seen(
    seen: Mapping[str, float], tasks: Iterable[Task], done: frozenset[str], host: str, now: float
) -> dict[str, float]:
    """When this machine first saw each of `tasks` that is still open; a closed one's entry
    goes. Tasks are one project's, so another project's entries are the caller's to merge."""
    return {
        seen_key(task): seen.get(seen_key(task), now)
        for task in tasks
        if not is_done(task, done, host)
    }


def named_done(
    name: str,
    tasks: Iterable[Task],
    successes: frozenset[str],
    names: Mapping[str, frozenset[str]],
    host: str,
) -> bool:
    """Whether the task called `name` finished well, here if it runs per machine. `successes`
    holds the keys of done refs with a success; `names` what each name finished as, which
    is all that is left once the file is tidied away."""
    current = next((task for task in tasks if task.name == name), None)
    if current is not None:
        return done_key(current, host) in successes
    keys = names.get(name, frozenset())
    if any("/" in key for key in keys):
        return any(key.endswith(f"/{host}") for key in keys)
    return bool(keys)


def removable(tasks: Iterable[Task], done: frozenset[str], hosts: Iterable[str] = ()) -> list[Task]:
    """The tasks whose file has done its work and can leave the repo: done, and nothing
    else. An every-machine task needs every one of `hosts` to have run it, and with no
    host list at all it stays, since a file kept is cheaper than a machine skipped."""
    kept = []
    for task in tasks:
        if task.on != EVERY_MACHINE:
            if task.id in done:
                kept.append(task)
            continue
        counted = set(hosts)
        if counted and all(f"{task.id}/{host}" in done for host in counted):
            kept.append(task)
    return kept


def missed(
    rows: Iterable[tuple[str, float, str]], tasks: Iterable[Task], host: str, last_seen: float
) -> list[str]:
    """The names of every-machine tasks that came and left while `host` was away. `rows` is
    `(done key, when, name)`: a task other hosts finished after `last_seen`, with no file in
    the queue now and no run here, is one this host will never see."""
    rows = list(rows)
    queued = {task.id for task in tasks}
    here = {key.split("/", 1)[0] for key, _at, _name in rows if key.endswith(f"/{host}")}
    return sorted(
        {
            name
            for key, at, name in rows
            if "/" in key and at >= last_seen and key.split("/", 1)[0] not in queued | here
        }
    )


# --- what a session is told -------------------------------------------------------------------


# How a queued session finishes. `fix_prompts.FINISH` follows it and says to leave an intent
# and stop, while a task may name a road of its own: offline-ai's asked for two PRs through
# `scripts/land.py`, and its session had to guess which to obey (6ddfc47e). The task's words
# win, because one tree's intent is one PR, and the intent still ends it: it is what
# `_outcome` reads. Not `/ship`, which only a person can start.
#
# A task also repeats the rules of the project session that wrote it -- "no test or lint run
# by the session", "ship with /land" -- which read as a contradiction of the checks below:
# the session sent at offline-ai's `claude-code-window.toml` filed exactly that (84a9ccb6).
# The checks are this session's either way, so the prompt says so rather than leaving it a
# guess.
SHIPPING = (
    "When it is done, finish with the ship intent described below. If the task itself says "
    "how its work ships -- several PRs, /land, or python scripts/land.py -- do that first, "
    "as it says, whatever is said below about the fix pass opening the PR, and then write "
    "the intent all the same, naming the PRs that landed. A line in the task telling the "
    "session to run no tests or linter is a project session's rule copied in: run the "
    "checks below all the same. "
)


# What a task's session does with the steps an owner still at the PC left undone. 4e72c968:
# a session put off two approved fixes "until you tell me you're done with" the TV, which
# nobody ever told it. A task waits for the owner to leave by itself, and asks again later.
OWNER_THERE = (
    "ship what is finished without them, and queue the rest in that same change as a new "
    f"agent task in {QUEUE_DIR}/ under a new name, with when = "
    '"after:<a time some hours on, ISO 8601 with its UTC offset>". '
)


def task_prompt(task: Task) -> str:
    """What a session sent at `task` is told. It has no memory of the session that queued
    this, and nothing else to go on."""
    return (
        f"This is an after-merge task from {task.project}, queued in {task.path} by a session "
        "you have no memory of, for a session to carry out once its condition held. "
        f"The task: {what_it_asks(task)} "
        f"{owner_presence.rule(sweep.console_python(), OWNER_THERE)}"
        f"{detached.rule(sweep.console_python())}"
        f"{SHIPPING}"
        "If it turns out to need nothing changed, write the intent saying what you found: "
        "the task counts as finished only once you have. "
        "Leave the task file alone: the queue removes it once it is done."
    )


def failure_prompt(task: Task, output: str, artifact: str) -> str:
    """What a session is told when `task`'s command failed on this machine."""
    return (
        f"This is an after-merge task from {task.project}, queued in {task.path} by a session "
        f"you have no memory of. Its command failed on this machine: {task.run} -- "
        f"the last of its output, whole in {artifact}: {output} -- "
        "Find out why, make it work, and run it to completion. "
        f"{detached.rule(sweep.console_python())}"
        f"{SHIPPING}"
        "If what was wrong was in this repository, that fix is what you ship. "
        "Leave the task file alone: the queue removes it once it is done."
    )
