#!/usr/bin/env python3
"""The one place a fix pass puts what it could not turn green: the harness-defect ledger.

The pass's contract is that every observation ends in one of three states -- green, in
flight with a deadline, or a finding on the ledger -- and never in a record line a person
has to notice. The ledger is the right sink because something already drains it: the
devkit session `fix_backlog.py` sends at the open backlog, which may fix the harness,
the pass itself, or the project a fixer failed on.

- `Finding` is one such outcome. `kind` leads the detail, since the ledger groups by
  detail (`harness_triage.Item.signature`), so one kind recurring is one group.
- `record_all` writes only what is not already open under the same signature: a pass
  every half hour would otherwise file the same stuck push 48 times a day.
- `Journal.step` runs one step of the pass and turns an exception into a finding, so
  one broken step costs that step and not the pass -- the crash that stops every later
  step is the one failure a self-correcting loop cannot report.
- `escalation` reads back what became of a problem the pass escalated: open (the devkit
  session has it) or resolved at some stamp, after which the problem gets fresh fixers.

Tested in `tests/test_fix_findings.py`.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import shutil
import subprocess
import sys
import time
import traceback
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness_triage as triage
import sweep

harness_events = triage.harness_events

FINDING = "fix-pass-finding"
FRICTION = "session-friction"

# Where a finding's long evidence goes (a traceback, a transcript excerpt): a ledger value
# is capped at a few hundred characters, and the tail of a traceback is the part that says
# why. Under the devkit checkout's ignored `logs/`, named by content so a recurrence
# overwrites rather than accumulates.
EVIDENCE_DIR = Path("logs") / "findings"

# What a step of the pass can raise that is a defect in it rather than a reason to stop
# the process: every built-in family a bug surfaces as, and a subprocess timing out. Named
# rather than `Exception`, so an interrupt still stops the pass; the pass adds its own
# error classes (`Journal.errors`), which derive from `Exception` directly.
STEP_ERRORS: tuple[type[Exception], ...] = (
    ArithmeticError,
    AssertionError,
    AttributeError,
    ImportError,
    LookupError,
    NameError,
    OSError,
    RuntimeError,
    TypeError,
    ValueError,
    subprocess.SubprocessError,
)


@dataclass(frozen=True)
class Finding:
    kind: str  # what went wrong, one slug: `push-failed`, `fixers-exhausted`, ...
    project: str  # the repo it is about; the pass itself is `devkit`
    detail: str  # one line saying what, stable across recurrences
    key: str = ""  # the dispatch problem it concerns, when there is one
    evidence: str = ""  # a path, a URL, or `transcript#L12`
    command: str = ""
    event: str = FINDING
    agent: str = ""  # the runtime a harvested transcript ran under; "" for the pass
    # A branch whose merge settles it: the finding is filed already resolved against it,
    # and `fix_verify` reopens it if that branch never lands. Not a ledger field.
    settles_with: str = ""
    # When the work that settles it was done (`stamp_of`), "" when unknown: the
    # resolution is held to that branch's merges from then, not from the filing, which
    # follows the ship and can follow the merge (f0308756). Not a ledger field.
    since: str = ""
    # When the turn a harvested friction reports was taken, or the session that wrote a
    # `logs/friction.md` line was sent (`stamp_of`), "" when unknown.
    # The harvest files it minutes later, and a fix resolved in between read as one that
    # did not hold (dc295ae5): `harness_triage.predates` and `fix_verify.ran_from` read
    # this before the row's own stamp, as they do a scheduled job's.
    started: str = ""

    @property
    def headline(self) -> str:
        return f"{self.kind}: {self.detail}"

    def at(self, evidence: str) -> Finding:
        """The same finding pointing at `evidence` instead, when there is any."""
        return replace(self, evidence=evidence) if evidence else self

    def fields(self) -> tuple[tuple[str, object], ...]:
        pairs: list[tuple[str, object]] = [("project", self.project), ("detail", self.headline)]
        pairs += [(name, value) for name, value in self._optional() if value]
        return tuple(pairs)

    def _optional(self) -> tuple[tuple[str, str], ...]:
        return (
            ("key", self.key),
            ("evidence", self.evidence),
            ("command", self.command),
            ("agent", self.agent),
            ("started", self.started),
        )


def signature(finding: Finding) -> tuple[str, str, str, str]:
    """The ledger's own grouping key for this finding, computed by the ledger's parser."""
    fields = finding.fields()
    if not finding.agent:
        fields = (*fields, ("agent", harness_events.agent_name()))
    line = harness_events.event_line("0", finding.event, fields)
    parsed = triage.parse_line(line)
    return parsed.signature if parsed else (finding.event, "", finding.project, finding.headline)


def fresh(findings: Iterable[Finding], items: list[triage.Item]) -> list[Finding]:
    """The findings with no open ledger item of the same signature, each once."""
    events = (FINDING, FRICTION)
    seen = {item.signature for item in triage.open_items(items, events)}
    kept: list[Finding] = []
    for finding in findings:
        sig = signature(finding)
        if sig not in seen:
            seen.add(sig)
            kept.append(finding)
    return kept


def record_all(
    findings: Iterable[Finding],
    items: list[triage.Item],
    devkit_dir: Path,
    code: tuple[tuple[str, str], ...] | None = None,
) -> list[Finding]:
    """Append every fresh finding to the ledger under `devkit_dir`; what was written.
    Bar one that says a name could not be looked up while this machine still cannot
    (`networked`). A `FINDING` also says which code judged it (`running_code`, or `code`
    in its place); a `FRICTION` row is a session's turn, dated by that session."""
    written = present(networked(fresh(findings, items)))
    if code is None and any(finding.event == FINDING for finding in written):
        code = running_code()
    for finding in written:
        ran = (code or ()) if finding.event == FINDING else ()
        harness_events.record(finding.event, (*finding.fields(), *ran), root=devkit_dir)
    settle(written, devkit_dir)
    return written


# The checkout whose code is running: what a finding is a judgement *of*, whatever
# project it is about and whichever `devkit_dir` holds the ledger.
CHECKOUT = Path(__file__).resolve().parents[1]
# Seconds `running_code` waits on git: it stands between a finding and the ledger.
GIT_TIMEOUT = 10


def running_code(root: Path = CHECKOUT, runner=sweep.run_windowless) -> tuple[tuple[str, str], ...]:
    """`filer=` and `head_at=` for a finding: the repo whose code judged it, and when the
    checkout that code ran from was last committed to; `()` when git cannot say.

    The pass runs `origin/green`, which trails the default branch by a gate, so a fix
    merged there is not the code filing until green reaches it. f97bc2fd: #801 stopped a
    stall being filed and merged at 14:37Z; the 15:04Z pass, two commits behind it, filed
    the stall again against tvshell, and `fix_verify.ran_from` had only the row's own
    stamp and project to read, so the group came back `RECURRED ... did not hold`. Spelled
    as `log-wrap.head_stamp` spells a scheduled job's, and read the same way."""
    try:
        done = runner(
            ["git", "log", "-1", "--format=%cI", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT,
            check=False,
        )
        when = _dt.datetime.fromisoformat(done.stdout.strip()) if done.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return ()
    if when is None:
        return ()
    stamp = when.astimezone(_dt.UTC).isoformat(timespec="seconds")
    return (("filer", harness_events.project_name(root)), ("head_at", stamp))


def networked(findings: list[Finding], lookup=None) -> list[Finding]:
    """`findings` bar those that say a lookup failed (`harness_events.says_unresolved`)
    while `harness_events.PROBE_HOST` does not resolve either, which is
    `harness_events.cut_off` asked once for the lot: offline, each probe waits.

    On 2026-11-12 a night without DNS filed eleven `regate-failed` rows at 04:01, one per
    checkout, each "check your internet connection", and a `pass-stale` for the fetch: no
    session could act on any of them until the network came back, and then there was
    nothing to act on."""
    said = [f for f in findings if harness_events.says_unresolved(f"{f.detail}\n{f.command}")]
    if not said or harness_events.resolves(lookup=lookup):
        return findings
    return [f for f in findings if f not in said]


def settle(written: list[Finding], devkit_dir: Path) -> list[str]:
    """Resolve each just-filed finding that names a branch, against that branch.

    A user correcting a session is filed as friction, and in the first supervised run
    seven of eight such rows had been fixed by the very session corrected, on the branch
    it then shipped; a fixer's own friction line saying "fixed on this branch" is the same
    case (`fix_reports.fixed_here`). Resolved-pending-merge rather than dropped: `fix_verify` reopens the
    row if the branch never becomes a merged PR, so the ones nobody fixed come back.

    Resolved as of `Finding.since` when known: the pass files a line after its tree
    shipped, often after its PR merged, and `fix_verify.relevant` discounts a branch's
    merge from before the resolution as a reused name's -- f0308756 was filed five
    minutes after #578 merged its fix, and reopened two days on.
    """
    pending = [f for f in written if f.settles_with]
    if not pending:
        return []
    open_now = triage.open_items(triage.load(devkit_dir), (FINDING, FRICTION))
    refs: list[str] = []
    for finding in pending:
        sig = signature(finding)
        ids = [item.id for item in open_now if item.signature == sig]
        if ids:
            note = f"the session it concerns went on to ship {finding.settles_with}"
            refs += triage.resolve(
                ids[:1], note, pr=finding.settles_with, root=devkit_dir, resolved=finding.since
            )
    return refs


def stamp_of(moment: object) -> str:
    """A ledger stamp (UTC, to the second) for an ISO time or an epoch mtime; "" for
    anything unreadable. A naive time is read as UTC, as `fix_verify` reads one."""
    try:
        if isinstance(moment, int | float):
            when = _dt.datetime.fromtimestamp(moment, _dt.UTC)
        elif isinstance(moment, str) and moment.strip():
            when = _dt.datetime.fromisoformat(moment.strip())
        else:
            return ""
    except (ValueError, OverflowError, OSError):
        return ""
    when = when if when.tzinfo else when.replace(tzinfo=_dt.UTC)
    return when.astimezone(_dt.UTC).isoformat(timespec="seconds")


# git's dubious-ownership refusal, by any of the lines it prints: the refusal, the owner,
# and the `safe.directory` hint a truncated detail may keep alone. It quotes the tree's
# path and a ship's detail leads with the tree's branch, so each tree an elevated session
# cut filed a group of its own -- two roguelike ships in one pass (936fd498, 91fa12f2)
# while the fix for the first, #467, was pending and would have held them all.
OWNERSHIP_MARKS = ("dubious ownership", "is owned by:", "add safe.directory")
OWNERSHIP = "git refused a tree another account owns (detected dubious ownership)"


def by_cause(project: str, detail: str) -> str:
    """`detail`, or one naming only its cause when that cause is one whose text names
    the tree it happened in; `project` stays, since the ledger groups by it anyway."""
    if any(mark in detail for mark in OWNERSHIP_MARKS):
        return f"{project}: {OWNERSHIP}"
    return detail


def file(journal: Journal | None, kind: str, project: str, detail: str, evidence: str = "") -> None:
    """Add one finding to `journal`, when the caller has one to add it to.

    A detail `by_cause` folds is kept whole as the evidence when there is no other."""
    if journal is None:
        return
    stable = by_cause(project, detail)
    if stable != detail and not evidence:
        evidence = evidence_file(detail, journal.devkit_dir, kind)
    journal.add(Finding(kind, project, stable, evidence=evidence))


def evidence_file(text: str, devkit_dir: Path, stem: str) -> str:
    """Keep a long piece of evidence beside the ledger; its path, or "" if unwritable."""
    digest = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:10]
    path = devkit_dir / EVIDENCE_DIR / f"{stem}-{digest}.txt"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    except OSError:
        return ""
    return str(path)


def kept(artifact: Path, devkit_dir: Path, stem: str) -> str:
    """A copy of `artifact` kept beside the ledger, for an artifact its job rewrites.

    `logs/installers.log` is rewritten by every `installers.py` run -- each pass, the
    daily job, any `status` -- so a finding citing it cited a file that was gone within
    the half hour (55655d1a). The copy is what the finding names; the artifact's own path
    when it cannot be read or copied, which is no worse than citing it was."""
    try:
        text = artifact.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return str(artifact)
    return evidence_file(text, devkit_dir, stem) or str(artifact)


PROGRAM_MISSING = "program-missing"


def crash_finding(name: str, exc: BaseException, where: str) -> Finding:
    """The finding for step `name` raising `exc`, its traceback kept at `where`.

    A program missing from PATH is one finding per program, whichever steps it took down,
    with no step name in the detail: the cause is the machine, and three steps that each
    needed `git` while an install had it off PATH are one problem (8fec5e52, 2522950b,
    b48af335). `present` drops it again if the program is back by the time it is filed."""
    if isinstance(exc, sweep.ProgramMissing):
        detail = f"{exc.program!r} is not on PATH, so the fix-pass steps that run it raised"
        return Finding(PROGRAM_MISSING, "devkit", detail, evidence=where, command=exc.program)
    detail = f"fix-pass step {name!r} raised {type(exc).__name__}: {exc}"
    return Finding("pass-step-crashed", "devkit", detail, evidence=where)


# How long filing waits for a missing program to come back, as `log-wrap.PATH_WAIT` does
# for a whole job. Inside what each pass keeps back past its own deadline to file in
# (`fix-pass.SEND_RESERVE_SECONDS`, the ship task's limit), which a test holds it to.
PATH_WAIT = 180
PATH_POLL = 5


def present(
    findings: list[Finding],
    which: Callable[[str], str | None] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> list[Finding]:
    """`findings` bar each `PROGRAM_MISSING` whose program resolves again: an install or
    upgrade took it off PATH for minutes, the next pass runs those steps again, and a
    session sent at it would find nothing missing. One still missing is filed.

    Looked for until `PATH_WAIT` is up, not once: a step that crashes late in the pass is
    filed inside the same upgrade, as `gh` was a second before its installer finished
    (c9c7e5b6). A program already on the ledger is never waited for: `fresh` ran first."""
    look = which or shutil.which

    def still_out(finding: Finding) -> bool:
        return finding.kind == PROGRAM_MISSING and look(finding.command) is None

    for _poll in range(PATH_WAIT // PATH_POLL):
        if not any(still_out(f) for f in findings):
            break
        (sleep or time.sleep)(PATH_POLL)
    return [f for f in findings if f.kind != PROGRAM_MISSING or still_out(f)]


@dataclass
class Journal:
    """What one pass found, gathered as it goes, and the steps that raised."""

    devkit_dir: Path
    findings: list[Finding] = field(default_factory=list)
    crashed: list[str] = field(default_factory=list)
    errors: tuple[type[Exception], ...] = STEP_ERRORS
    # Told each step's name as it starts: the pass prints it, so a pass the watchdog
    # stopped leaves a timeline of where its minutes went.
    trace: Callable[[str], None] | None = None
    # Seconds before the pass's deadline; at or past it a step is not run but listed in
    # `late`, so the pass reaches its record before the watchdog stops it.
    left: Callable[[], float] | None = None
    late: list[str] = field(default_factory=list)

    def add(self, *found: Finding) -> None:
        self.findings.extend(found)

    def step(
        self,
        name: str,
        fn: Callable[..., object],
        *args,
        default=None,
        always: bool = False,
        **kwargs,
    ):
        """`fn(*args, **kwargs)`, or `default` with a finding when it raises -- or, past
        the deadline, `default` with `name` in `late`, unless `always` (a step that keeps
        its own time). A step started before the deadline has its `gh` and git calls end
        by it (`sweep.until`): a step that starts in time is not one that ends in time."""
        deadline = None
        if not always and self.left is not None:
            left = self.left()
            if left <= 0:
                self.late.append(name)
                return default
            deadline = time.monotonic() + left
        if self.trace is not None:
            self.trace(name)
        try:
            with sweep.until(deadline):
                return fn(*args, **kwargs)
        except self.errors as exc:
            trace = traceback.format_exc()
            where = evidence_file(trace, self.devkit_dir, f"step-{name}")
            self.crashed.append(name)
            self.add(crash_finding(name, exc, where))
            return default


# --- what became of an escalation ------------------------------------------------------


@dataclass(frozen=True)
class Escalation:
    open: bool  # a finding about this problem is still on the ledger, unresolved
    resolved_at: str  # the newest resolution of one, ISO; "" when none was ever resolved
    fixed_by: str = ""  # that resolution's `pr=`: the PR or branch holding the fix


NOT_ESCALATED = Escalation(False, "")


def escalation(problem: str, items: list[triage.Item]) -> Escalation:
    """What the ledger says about findings filed under `problem` (their `key=`)."""
    mine = {i.id for i in items if i.event == FINDING and i.fields.get("key") == problem}
    if not mine:
        return Escalation(False, "")
    verdicts = triage.verdicts(items)
    still_open = any(verdicts.get(ref, ("", ""))[0] != triage.RESOLVED_EVENT for ref in mine)
    stamps = [
        verdicts[ref][1]
        for ref in mine
        if ref in verdicts and verdicts[ref][0] == triage.RESOLVED_EVENT
    ]
    newest = max(stamps, default="")
    fixes = [
        i.fields.get("pr", "")
        for i in items
        if i.event == triage.RESOLVED_EVENT and i.fields.get("ref") in mine and i.stamp == newest
    ]
    return Escalation(still_open, newest, fixes[-1] if fixes else "")


def after(stamp: str, when: str) -> bool:
    """Whether ISO `when` is later than ISO `stamp`; everything is after an empty stamp."""
    if not stamp:
        return True
    try:
        return _dt.datetime.fromisoformat(when) > _dt.datetime.fromisoformat(stamp)
    except ValueError:
        return when > stamp
