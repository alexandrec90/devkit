#!/usr/bin/env python3
"""The read half of the harness-events ledger: what is still open, and what was fixed.

`harness_events.py` gave the harness a place to record what it did to an agent, and
`report-harness-defect.py` gave an agent a place to record its judgment of it. Neither
gave anyone a way to say **"that one is fixed"** -- the ledger is append-only by design,
so the only state an event ever had was its own existence.

That is not a cosmetic gap. `workspace-status.events_line` reported the triage backlog
by counting the last seven days, which means an event left the session-start line by
**ageing out**, never by being dealt with: a defect fixed the same hour kept being
counted for a week, and one nobody looked at vanished silently on day eight. The two
failure directions are the ones a debt list must not have, and it had both.

So a resolution is itself an event -- `triage-resolved`, carrying `ref=<item id>` -- and
"open" means an event with no resolution naming it. Three properties follow, and a
change here has to keep all three:

- **The ledger stays append-only, and carries no state file.** A separate file recording
  what is resolved was the alternative, and it is the one `events_line`'s own docstring
  already rejected: a second file that can go stale, for a list this short. (It is no
  longer a *single* file -- there is one shard per machine, unioned on read -- but that
  is a partition of the same append-only log, not state kept beside it.)
- **An id is content-addressed** (`item_id`), not a line number, so appending never
  renumbers anything and a resolution recorded months ago still names its event.
- **Nothing here can mark an item resolved on its own.** Ageing out was the silent
  laundering that made the count meaningless; a resolution needs a `--note` saying what
  actually fixed it, exactly as `.devkit-untested.txt` refuses to be seeded over.

Tested in `tests/test_harness_triage.py`.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import re
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent / "hooks"))
import harness_events  # noqa: E402 - sibling hooks dir, put on the path just above
import project_registry  # noqa: E402 - a sibling, imported after the path edit above
import utf8_console  # noqa: E402 - a sibling, imported after the path edit above

# The event names that mean a human or an agent should look. Kept here rather than in
# `workspace-status.py` so the session-start line and this tool cannot disagree about
# what the backlog is; `workspace-status` imports it.
TRIAGE_EVENTS = (
    "agent-report",
    "guard-spawn-failed",
    "codex-translation-gap",
    # `log-wrap.py --always`, i.e. a job on a schedule. Its artifact is overwritten per
    # run, so a job failing every night keeps only last night's reason and nothing says
    # how long it has been going -- which is how the nightly release failed three times
    # unnoticed. Here it is append-only and open until something resolves it.
    "scheduled-job-failed",
    # The fix pass's own dead ends -- a step that crashed, a push that keeps failing, a
    # problem fixers could not move -- and the friction it reads out of session
    # transcripts. Both are `fix_findings.py`'s; here because this list is the backlog.
    "fix-pass-finding",
    "session-friction",
    # The daily `workspace-status.py` pass's findings that say something is broken -- a
    # missing toolchain piece, drifted branch policy, a refused workspace publish -- which
    # otherwise ended at a toast (`workspace-status.FAILURES` decides which ones).
    "workspace-failure",
)
RESOLVED_EVENT = "triage-resolved"
# A resolution whose fix never landed -- its PR closed unmerged, or no PR ever opened
# from the branch it names -- is undone by one of these (`fix_verify.py`). Append-only
# like everything else: the later of the two verdicts on a ref is the one that stands.
REOPENED_EVENT = "triage-reopened"
# On a resolution written again after its fix moved branch: when it was first made.
RESOLVED_FIELD = "resolved"

# The field each event name carries its human-readable substance in, in preference
# order. A signature groups by it, so `--resolve-like` can retire one recurrence of a
# defect and every other recurrence of the same one with it.
DETAIL_KEYS = ("message", "detail", "command", "files")
SIGNATURE_WIDTH = 80

ARTIFACT = Path("logs") / "harness-triage.log"

# How much of a `RECURRED` group's history `verdict_lines` lists: the newest fixes tried,
# and a few refs of each -- any one is a `ref=` a grep of the ledger finds. This ledger's
# worst group had 13 distinct fixes, one of them retiring 24 rows.
TRIED_SHOWN = 8
REFS_SHOWN = 3

# What a row says before a step it claims only a person can take. `collectors.PERSON_STEP`
# writes it, held equal by a test. Writing it is a claim, not a verdict: `awaiting_person`
# honours it only for a step `PERSON_ONLY` names.
PERSON_STEP = "a person's step:"

# **The only steps that are the owner's.** Every other step a row names -- an elevated
# command, an install, an environment variable, a reboot, a trust prompt, a disabled job --
# goes to a fixer, which takes it: every PC's SSH login is an administrator's (`ssh <host>`
# runs at High integrity, this PC itself through a peer), so "elevated" is never a reason.
# On 2026-12-19 all six of the dashboard's "your step" rows were of that kind, two of them
# a fixer handing the owner back the work it was sent to do. Adding a pattern here is
# deciding that a person must act: only for what needs the owner's own hands, account
# or money. `tests/test_harness_triage.py` holds the list.
PERSON_ONLY = (
    # A sign-in through a browser, with the owner's own account and second factor.
    re.compile(r"\bauth login\b"),
    # The same, for a site that challenged the owner's account: a captcha is by design a
    # human's, and its code goes to the owner's phone or mail. social-scraper files
    # "run `uv run social-scraper login x` ... (a captcha or a code)" (106238c3).
    re.compile(r"\bcaptcha\b", re.IGNORECASE),
    # A PC that is off: no process on the tailnet can switch it on.
    re.compile(r"\bpower on\b"),
    # Money: the GitHub account's billing.
    re.compile(r"\bActions billing\b"),
    # Publishing a private repository: the owner's code, and not undone by a revert.
    re.compile(r"\bmake \S+ public\b"),
)


def person_only(step: str) -> bool:
    """Whether `step` is one only the owner can take (`PERSON_ONLY`)."""
    return any(pattern.search(step) for pattern in PERSON_ONLY)


@dataclass(frozen=True)
class Item:
    """One ledger line, parsed. `raw` is kept so the id can be recomputed from it."""

    stamp: str
    event: str
    fields: dict[str, str] = field(default_factory=dict)
    raw: str = ""

    @property
    def id(self) -> str:
        return item_id(self.raw)

    @property
    def project(self) -> str:
        """The repo, normalised on read as well as on write.

        The writers recorded a box directory name for months (`harness_events.
        project_name` is the fix), and the ledger is append-only, so those rows keep
        saying `devkit--guard-quoted-redirect-0823` forever. Normalising here is what
        makes a signature group across them instead of splitting one recurring defect
        into one pseudo-project per box.
        """
        return harness_events.project_name(Path(self.fields.get("project", "-")))

    @property
    def agent(self) -> str:
        """Which runtime's hook wrote this row -- `claude`, `codex`, or `unknown`.

        Unknown is not a degenerate case to paper over: every row written before
        `harness_events.agent_name` existed has no `agent=` field and never will, the
        ledger being append-only, so the honest answer for those is that nobody
        recorded it.
        """
        return self.fields.get("agent", "").strip(" -") or harness_events.UNKNOWN_AGENT

    @property
    def host(self) -> str:
        """Which machine's harness wrote this row.

        Deliberately absent from `signature`: see `harness_events.HOST_ENV`. One defect
        hit on two machines is one defect, and a single `--resolve-like` has to retire
        both copies. Which machines saw it is evidence -- "only reproduces on the
        laptop" is a real diagnosis -- and `render` shows it for that reason.
        """
        return self.fields.get("host", "").strip(" -") or harness_events.UNKNOWN_HOST

    @property
    def detail(self) -> str:
        for key in DETAIL_KEYS:
            if self.fields.get(key, "").strip(" -"):
                return self.fields[key]
        return "-"

    @property
    def signature(self) -> tuple[str, str, str, str]:
        """What `--resolve-like` treats as the same defect recurring.

        `agent` is in here because the same hook does not behave the same under both
        runtimes, so identical prose from Codex and from Claude is **not** one defect
        recurring -- the capped-Bash gate is unported to Codex, and a PreToolUse
        response that re-aims a call under Claude is dropped under Codex. Grouping the
        two together let one fix retire the other's evidence, which is the failure the
        user of this ledger described: a hook reporting an error for Codex says nothing
        about whether Claude has it too.

        A row's `cause` (`log-wrap.py`'s `failure_cause`) is part of its detail here: a
        scheduled job's message names only the job, so without it every failure of one
        job was one group and a new cause read `RECURRED` over an unrelated fix (950c4a96).
        """
        detail = self.detail[:SIGNATURE_WIDTH]
        if cause := self.fields.get("cause", "").strip(" -"):
            detail = f"{detail} | {cause[:SIGNATURE_WIDTH]}"
        return (self.event, self.agent, self.project, detail)


def item_id(raw: str) -> str:
    """A stable handle for one ledger line.

    Content-addressed on purpose: the ledger is append-only, so a positional id would
    be correct only until the next event, and a resolution recorded against one would
    silently come to name a different line.
    """
    return hashlib.blake2s(raw.strip().encode("utf-8", "replace"), digest_size=4).hexdigest()


def parse_line(raw: str) -> Item | None:
    """One ledger line as an `Item`; None for a blank or malformed one.

    Malformed is not an error worth raising: the ledger is written by best-effort
    appenders from several processes, and one torn line must not stop the read side.
    """
    text = raw.strip()
    if not text:
        return None
    stamp, _, rest = text.partition("\t")
    if not rest.startswith("event="):
        return None
    pairs = rest.split("\t")
    fields: dict[str, str] = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if sep:
            fields[key] = value
    event = fields.pop("event", "")
    if not event:
        return None
    return Item(stamp=stamp, event=event, fields=fields, raw=text)


def read_items(text: str) -> list[Item]:
    """Every parseable event in ledger `text`, in file order."""
    return [item for item in (parse_line(line) for line in text.splitlines()) if item]


def verdicts(items: list[Item]) -> dict[str, tuple[str, str]]:
    """`ref -> (event, stamp)` of the latest resolution or reopening naming each ref.

    By stamp, not file order: shards are unioned, and a reopening written on one
    machine must undo a resolution written on the other.
    """
    latest: dict[str, tuple[str, str]] = {}
    for item in items:
        ref = item.fields.get("ref", "")
        if item.event not in (RESOLVED_EVENT, REOPENED_EVENT) or not ref:
            continue
        if ref not in latest or item.stamp >= latest[ref][1]:
            latest[ref] = (item.event, item.stamp)
    return latest


def resolved_refs(items: list[Item]) -> set[str]:
    """Every item id whose latest verdict is a `triage-resolved`."""
    return {ref for ref, (event, _) in verdicts(items).items() if event == RESOLVED_EVENT}


def open_items(items: list[Item], events: tuple[str, ...] = TRIAGE_EVENTS) -> list[Item]:
    """The triage events with no resolution naming them, newest first."""
    done = resolved_refs(items)
    found = [i for i in items if i.event in events and i.id not in done]
    return list(reversed(found))


def for_agent(items: list[Item], agent: str) -> list[Item]:
    """Only the rows some runtime's hooks wrote. `""` keeps everything.

    Triage is per-agent work far more often than not: a Codex-only block is evidence
    about the translation layer, and reading it while fixing Claude's side wastes the
    pass. `unknown` selects the rows that predate the field.
    """
    wanted = agent.strip().lower()
    return [i for i in items if not wanted or i.agent == wanted]


def groups(items: list[Item]) -> list[tuple[tuple[str, str, str, str], list[Item]]]:
    """Open items collected by signature, most recurrences first.

    24 of the first 39 items in this machine's backlog were one spawn race recorded 24
    times. Listing them flat reads as 24 problems, which is how a backlog stops being
    read at all.
    """
    buckets: dict[tuple[str, str, str, str], list[Item]] = {}
    for item in items:
        buckets.setdefault(item.signature, []).append(item)
    return sorted(buckets.items(), key=lambda kv: (-len(kv[1]), kv[0]))


def past_fixes(history: list[Item]) -> dict[tuple[str, str, str, str], list[Item]]:
    """`signature -> resolutions`, oldest first, of every resolution still standing on an
    item of it.

    A group that is open *and* has one of these came back after it was retired: the fix
    repaired an instance and left the cause. That is the difference between a durable
    fix and an ad hoc one, and nothing else on the ledger shows it. The rows themselves,
    not their notes: `verdict_lines` lists each fix's ref, PR and date, which a sweep
    cannot find by grepping the group id -- that is a hash of the newest row, written
    nowhere (cab2dfdd).
    """
    by_id = {item.id: item for item in history}
    standing = resolved_refs(history)
    found: dict[tuple[str, str, str, str], list[Item]] = {}
    for item in history:
        ref = item.fields.get("ref", "")
        if item.event == RESOLVED_EVENT and ref in standing and ref in by_id:
            found.setdefault(by_id[ref].signature, []).append(item)
    return found


def fixes_tried(resolutions: list[Item]) -> list[tuple[str, str, list[str], str]]:
    """`(when, pr, refs, note)` per distinct fix, oldest first.

    One `--resolve-like` writes a row per id it retires, all with one note and one PR, so
    ten rows are often two fixes: listed per row, the earlier fix scrolls past behind
    copies of the later one. A fix is its PR when it names one -- `fix_verify` retires the
    rows filed while a fix waited once per resolution in flight, each with its own note,
    which made one merged PR six lines -- else its note. `when` and `note` are its first
    row's; `refs` each once, in order."""
    by_fix: dict[str, tuple[str, str, str, list[str]]] = {}
    for item in resolutions:
        pr, note = item.fields.get("pr", "").strip(" -"), item.fields.get("note", "")
        fix = by_fix.setdefault(pr or f"note:{note}", (resolved_at(item), pr, note, []))
        if (ref := item.fields.get("ref", "")) not in fix[3]:
            fix[3].append(ref)
    return [(when, pr, refs, note) for when, pr, note, refs in by_fix.values()]


def reopened(history: list[Item]) -> dict[str, str]:
    """`ref -> what happened` for each item whose latest verdict is a reopening: why it
    was reopened, and the resolution that undid, with the `pr=` it named.

    Without it an open group read only as `RECURRED` over an older, unrelated note,
    while its own resolution -- right about the fix, wrong about the branch, which was
    carried to another name before it merged -- had been reopened by `fix_verify`, whose
    note says to resolve again naming the PR. 3355a63a's session found that by grepping
    the raw ledger.
    """
    latest = verdicts(history)
    undone: dict[str, Item] = {}
    why: dict[str, str] = {}
    for item in history:
        ref = item.fields.get("ref", "")
        if item.event == RESOLVED_EVENT and (ref not in undone or item.stamp >= undone[ref].stamp):
            undone[ref] = item
        elif item.event == REOPENED_EVENT and latest.get(ref) == (REOPENED_EVENT, item.stamp):
            why[ref] = item.fields.get("note", "")
    found: dict[str, str] = {}
    for ref, note in why.items():
        was = undone.get(ref)
        named = f" (pr={was.fields.get('pr', '')})" if was and was.fields.get("pr") else ""
        found[ref] = f"{note}; the resolution it undid{named}: " + (
            was.fields.get("note", "") if was else "none on record"
        )
    return found


def pending_groups(
    history: list[Item], in_flight: Mapping[str, str]
) -> dict[tuple[str, str, str, str], str]:
    """`signature -> pr` of each group whose latest standing resolution is a fix that has
    not landed yet (`in_flight`, `ref -> pr`, is `fix_verify.in_flight`'s).

    Rows after such a resolution are the defect still happening on the default branch
    while its fix waits: not a recurrence, and nothing a sweep can do but re-prove it
    (d677ea57). The fix pass reopens the resolution if that PR closes unmerged.
    """
    by_id = {item.id: item for item in history}
    latest: dict[tuple[str, str, str, str], tuple[str, str]] = {}  # signature -> (stamp, ref)
    for ref, (event, stamp) in verdicts(history).items():
        if event != RESOLVED_EVENT or ref not in by_id:
            continue
        sig = by_id[ref].signature
        if sig not in latest or stamp >= latest[sig][0]:
            latest[sig] = (stamp, ref)
    return {sig: in_flight[ref] for sig, (_, ref) in latest.items() if ref in in_flight}


def person_step(item: Item) -> str:
    """The step a row's run said only a person can take (`PERSON_STEP`), or "".

    Read off `said` before `cause`: `cause` is cut at `log-wrap.CAUSE_WIDTH`, and the step
    comes last on its line, after what went wrong. A pass finding has neither and says it
    in its `detail` (`fix_loop.LOGIN_DETAIL`), and an agent report in its `message`
    (c480340e).

    A `session-friction` row is a report in prose, so a marker inside its quotation marks
    or backticks is the convention being quoted, not a step asked for (baca6a76, which no
    fixer was sent at). Only there: a job's own line may be cut mid-quote."""
    for name in ("said", "cause", "detail", "message"):
        before, marker, step = item.fields.get(name, "").partition(PERSON_STEP)
        if not marker:
            continue
        if item.event == "session-friction" and any(before.count(q) % 2 for q in '"`'):
            continue
        return step.strip(" -")
    return ""


def awaiting_person(items: list[Item], here: str = "") -> dict[tuple[str, str, str, str], str]:
    """`signature -> step` of each group whose newest row names a step only the owner
    can take (`person_only`). Any other step its row names is a fixer's to take.

    The newest row, because it is what the job says now: a group that went on failing
    for a reason a fixer can reach is a fixer's again. No resolution is implied -- the
    group stays open until it is retired with the step taken and the job passing.

    With `here`, this machine's name, a step no row of which was filed here says where
    it is owed (`where_owed`): a peer's "run `claude auth login` on this machine" read
    on desktop-ml5f3pj names the wrong PC unless it does."""
    return {
        bucket[0].signature: where_owed(step, bucket, here)
        for _, bucket in groups(items)
        if (step := person_step(bucket[0])) and person_only(step)
    }


def where_owed(step: str, bucket: list[Item], here: str = "") -> str:
    """`step`, led by the PCs that filed it when `here` is given and is none of them and
    the step does not already name them all. A row with no host predates the stamp, and
    was this PC's: no peer's is mirrored without one."""
    hosts = sorted({item.host for item in bucket})
    unnamed = harness_events.UNKNOWN_HOST in hosts
    if not here or unnamed or here in hosts or all(host in step for host in hosts):
        return step
    return f"on {', '.join(hosts)}: {step}"


# --- fixes in flight ------------------------------------------------------------------
#
# What `fix_verify.py` holds a resolution to, kept here rather than there because the CLI
# below shows those groups as pending too, and `fix_verify` imports this module.

# How far back a resolution is still checked against the fix it names.
VERIFY_WINDOW = _dt.timedelta(days=14)
# `fix_verify`'s settled refs, beside the pass's dispatch ledger (`fix-pass.py`).
VERIFIED_CACHE_NAME = "triage-verified.json"

PR_URL = re.compile(r"github\.com/[^/\s]+/(?P<repo>[^/\s]+)/pull/(?P<number>\d+)")
PR_NUMBER = re.compile(r"^#?(?P<number>\d+)$")
# A branch: `agent/fix-x-0919`, or a `claude --worktree` one, which has no slash
# (`worktree-proud-greeting-pinwheel`). Wanting the slash left 17 resolutions onto such a
# branch neither in flight nor verified (2026-10-01). A bare word is not one: `-` is
# the no-fix verdict.
BRANCH = re.compile(r"^[\w.-]+(?:/[\w.-]+)+$|^(?=[\w.-]*[A-Za-z])[\w.]+(?:-[\w.]+)+$")


@dataclass(frozen=True)
class Resolution:
    ref: str
    stamp: str
    pr: str
    note: str


def target(pr: str) -> tuple[str, str]:
    """`(project, number-or-branch)` a resolution's `pr=` names; `("", "")` for none.

    A bare number is a devkit PR, the ledger being devkit's. A URL names its repo. A
    value shaped like a branch (`agent/fix-x-0919`) is looked up in every project.
    """
    text = pr.strip().rstrip(".,;")
    if found := PR_URL.search(text):
        return found["repo"], found["number"]
    if found := PR_NUMBER.match(text):
        return "devkit", found["number"]
    if BRANCH.match(text):
        return "", text
    return "", ""


def unreadable_pr(pr: str) -> str:
    """Why `--pr` cannot be checked, or "" when `target` reads it or none was given.

    A branch's GitHub page (`.../tree/<branch>`) was taken, printed "resolved", and named
    nothing `fix_verify` could follow, so that fix could never reopen its group."""
    text = pr.strip()
    if not text or text == "-" or target(text) != ("", ""):
        return ""
    return (
        f"--pr {text!r} names no PR or branch: give a number, a github.com/<owner>/<repo>/"
        "pull/<n> URL, or the branch name itself"
    )


def recent(
    items: list[Item], now: _dt.datetime, window: _dt.timedelta = VERIFY_WINDOW
) -> list[Resolution]:
    """Resolutions that still stand, from inside `window`, that name something to check."""
    standing = verdicts(items)
    found = []
    for item in items:
        ref = item.fields.get("ref", "")
        if item.event != RESOLVED_EVENT or standing.get(ref) != (item.event, item.stamp):
            continue
        made = resolved_at(item)
        if not target(item.fields.get("pr", ""))[1] or not within(made, now, window):
            continue
        found.append(Resolution(ref, made, item.fields.get("pr", ""), item.fields.get("note", "")))
    return found


def within(stamp: str, now: _dt.datetime, window: _dt.timedelta) -> bool:
    try:
        return now - _dt.datetime.fromisoformat(stamp) <= window
    except ValueError:
        return False


def load_settled(path: Path) -> set[str]:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {str(ref) for ref in loaded} if isinstance(loaded, list) else set()


def in_flight(items: list[Item], cache_path: Path, now: _dt.datetime) -> dict[str, str]:
    """`ref -> pr` of every resolution whose fix has not landed: standing, recent, naming
    a PR or branch, and not settled. `fix_verify.verify` reopens the closed and the
    never-opened, so after it runs what is left here is open or still inside its grace --
    in flight, and what `pending_groups` keeps from being dispatched as a recurrence."""
    settled = load_settled(cache_path)
    return {r.ref: r.pr for r in recent(items, now) if r.ref not in settled}


def verified_cache(ledger: Path) -> Path:
    """Where the fix pass keeps its settled refs, for the ledger shard at `ledger`:
    beside its dispatch ledger, in the workspace's box root (`fix-pass.py`)."""
    import worktree_tiers  # the hooks dir, put on the path at the top of this module

    workspace = ledger.parent.parent.parent  # <workspace>/devkit/logs/<shard>
    return workspace / worktree_tiers.BOXES_DIR_NAME / VERIFIED_CACHE_NAME


def in_flight_here(items: list[Item], cache: Path, now: _dt.datetime) -> dict[str, str]:
    """`in_flight` as the fix pass computes it, or nothing without its cache.

    The CLI used to render with no `pending` at all, so a group the pass was holding for
    an unmerged fix (and so never sent) printed as `RECURRED ... that fix did not hold`
    and counted as open: a sweep ending on `harness_triage.py`, as the skill says to, read
    a live defect that the pass had deliberately left to its PR. A missing cache claims
    nothing, because with no settled refs a fix that *had* merged would read as pending
    and hide a real recurrence.
    """
    return in_flight(items, cache, now) if cache.is_file() else {}


# --- groups a dispatched session holds ------------------------------------------------
#
# The pass hands a ledger session its groups as this very artifact, under the tree's
# `fix_plan.EVIDENCE_DIR`; its header and `ids` lines name every id it was sent at.
HANDED_IDS = re.compile(r"^=== .*\[(?P<head>[0-9a-f]{8})\](?: \(x\d+, since \S+\))? ===$")
HANDED_MORE = re.compile(r"^  ids    (?P<ids>[0-9a-f ]+)$")


def handed_ids(text: str) -> set[str]:
    """Every item id a handed-over triage log names."""
    found: set[str] = set()
    for line in text.splitlines():
        if match := HANDED_IDS.match(line):
            found.add(match["head"])
        elif match := HANDED_MORE.match(line):
            found.update(match["ids"].split())
    return found


def held_groups(root: Path, live: Callable[[Path], bool], own: Path = REPO_ROOT) -> dict[str, Path]:
    """`item id -> tree` for each id a session still at work in one of `root`'s
    `.claude/worktrees` trees was sent at; never `own`, the tree asking.

    a6c2b36e: the pass sent 1010-7 at 62606423 at 02:33, and a `/supervise-fix-pass`
    session read this backlog at 02:47, saw the group open, and fixed it too: nothing
    here said a fixer already had it, so one of the two branches was thrown away.
    """
    held: dict[str, Path] = {}
    try:
        trees = sorted((root / ".claude" / "worktrees").iterdir())
    except OSError:
        return held
    mine = os.path.normcase(str(own.resolve()))
    for tree in trees:
        handed = sorted(tree.glob(f"logs/gate/*/{ARTIFACT.name}"))
        if not handed or os.path.normcase(str(tree.resolve())) == mine or not live(tree):
            continue
        for path in handed:
            try:
                ids = handed_ids(path.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
            for one in ids:
                held.setdefault(one, tree)
    return held


def at_work(now: _dt.datetime) -> Callable[[Path], bool]:
    """Whether a tree's session is still at work: `fix_reports.active_transcript`, which
    the pass holds a tree's fixers by. Imported here, not at the top: `fix_verify`
    imports this module, and `fix_reports` would bring the pass's modules with it."""
    import fix_reports

    return lambda tree: fix_reports.active_transcript(tree, now) is not None


# --- open PRs a group names -----------------------------------------------------------
#
# A branch a group's own text names: a task branch (`agent/fix-harness-ledger-1011-9`)
# or a `claude --worktree` one. Narrower than `BRANCH`, which judges a whole `pr=` value
# and in free text would take every hyphenated word ("re-aligns", "data-lake"). The
# lookbehind keeps a tree's slug inside a path (`...-claude-worktrees-x/`) out.
NAMED_BRANCH = re.compile(r"(?<![\w./-])(?:agent/[\w./-]*\w|worktree-[\w-]*\w)")
NAMING_KEYS = (*DETAIL_KEYS, "cause", "said")


def named_branches(bucket: list[Item]) -> list[str]:
    """Every branch a group's rows name, first seen first."""
    found: dict[str, None] = {}
    for item in bucket:
        for key in NAMING_KEYS:
            for match in NAMED_BRANCH.finditer(item.fields.get(key, "")):
                found.setdefault(match.group(0), None)
    return list(found)


def open_pr_lines(bucket: list[Item], prs: Mapping[str, str]) -> list[str]:
    """A line for each branch the group names that has an open PR (`prs`, `branch ->
    what it is`, is `fix_backlog.open_prs`'s).

    e3d8cb27: d32ffcc2's row named `agent/fix-harness-ledger-1011-9`, whose #629 was
    open, red on its own diff, and the fix the group extended; the text said none of
    that, and the session handed it spent several calls finding the PR.
    """
    return [
        f"  OPEN PR  {prs[branch]} on {branch} -- this group names a fix not merged yet: "
        "read its diff and gate before writing another, and put a fix that extends it in "
        "its tree (the skill's section 3)"
        for branch in named_branches(bucket)
        if branch in prs
    ]


def render(
    items: list[Item],
    history: list[Item] | None = None,
    pending: Mapping[tuple[str, str, str, str], str] | None = None,
    held: Mapping[str, Path] | None = None,
    prs: Mapping[str, str] | None = None,
) -> str:
    """The open backlog as text -- the artifact, and what the CLI prints. With the whole
    `history`, a group that recurred after a resolution says so; one in `pending`
    (`pending_groups`) says its fix is in flight instead, one awaiting a person
    (`awaiting_person`) names the step, one in `held` (`held_groups`) names the session
    already sent at it, and one naming a branch in `prs` names that branch's open PR."""
    if not items:
        return "harness-triage: nothing open\n"
    fixes = past_fixes(history or [])
    back = reopened(history or [])
    pending = pending or {}
    held = held or {}
    awaiting = awaiting_person(items)
    lines = [
        "# source: scripts/harness_triage.py",
        f"# open: {count_line(items, pending, awaiting)}",
        "",
    ]
    for (event, agent, project, _), bucket in groups(items):
        head = bucket[0]
        lines.extend(head_lines(f"{event}  [{agent}]  {project}", bucket))
        lines.extend(f"  REOPENED {i.id} -- {back[i.id]}" for i in bucket if i.id in back)
        if step := awaiting.get(head.signature):
            lines.append(awaiting_line(head.id, step))
        else:
            lines.extend(
                verdict_lines(pending.get(head.signature), fixes.get(head.signature), bucket)
            )
        lines.extend(open_pr_lines(bucket, prs or {}))
        holder = next((held[i.id] for i in bucket if i.id in held), None)
        if holder:
            lines.append(
                f"  IN HAND at {holder} -- a session sent at this group is still at work "
                "there: leave it to that session"
            )
        lines.append("")
    lines.append(
        "resolve: python scripts/harness_triage.py --resolve-like <id> --note '<what fixed it>'"
    )
    return "\n".join(lines) + "\n"


def head_lines(title: str, bucket: list[Item]) -> list[str]:
    """A group's header and what its newest row says: where, what, and every id."""
    head = bucket[0]
    seen = f" (x{len(bucket)}, since {bucket[-1].stamp})" if len(bucket) > 1 else ""
    lines = [f"=== {title}  [{head.id}]{seen} ===", f"  when   {head.stamp}"]
    seen_on = sorted({i.host for i in bucket} - {harness_events.UNKNOWN_HOST})
    if seen_on:
        lines.append(f"  host   {' '.join(seen_on)}")
    lines.append(f"  detail {head.detail}")
    # Where the skill's §1 table says diagnosis starts. Left out, a sweep greps the
    # raw ledger for a transcript line the grouped report had already read past.
    # `cwd` anchors any relative path an agent-report's message or command cites, and
    # `said` is the cause as the run printed it, before `cause` folded it (718f71c4).
    # `artifact` is a failed job's kept output: left out, 8751095b's sweep found the
    # 240 s timeout only by searching the checkout's `logs/` for it. `mirror` is this PC's
    # copy of what a peer's row cites (`ledger_mirror.py`).
    for name in ("cause", "said", "cwd", "command", "artifact", "evidence", "mirror", "version"):
        if head.fields.get(name, "").strip(" -"):
            lines.append(f"  {name:<6} {head.fields[name]}")
    if len(bucket) > 1:
        lines.append(f"  ids    {' '.join(i.id for i in bucket)}")
    return lines


def awaiting_line(ref: str, step: str) -> str:
    """What a group awaiting a person says in place of a verdict: the step, that no fixer
    is sent, and how it is retired once taken."""
    return (
        f"  AWAITS A PERSON -- {step} -- no fixer is sent at it. Once the job has passed "
        f"since this row: python scripts/harness_triage.py --resolve-like {ref} "
        "--note '<the step taken>; the job passed at <when>'"
    )


def _moment(stamp: str) -> _dt.datetime | None:
    try:
        return _dt.datetime.fromisoformat(stamp)
    except ValueError:
        return None


def predates(bucket: list[Item], resolution: Item) -> bool:
    """Whether every row of `bucket` reports a run that began before `resolution` was
    written -- and so before the fix it names could have merged, on older code.

    a628005c: a release run began at 20:08, the fix was resolved at 20:29 and merged at
    20:31, and the run failed at 20:48 on the code it started with; the group read
    `RECURRED ... that fix did not hold`, which no run that old can show. A row's start is
    its `started=` (`log-wrap.record_failure`, a harvested session's turn,
    `session_friction.session_findings`, or the dispatch of the session that wrote a
    friction line, `fix_loop._file_friction`), else when it was filed; an unreadable time is never old enough. `fix_verify.covered` retires such rows once it sees the
    merge; this is what the backlog says before it has.
    """
    written = _moment(resolved_at(resolution))
    if not bucket or written is None or written.tzinfo is None:
        return False
    for item in bucket:
        began = _moment(item.fields.get("started", "")) or _moment(item.stamp)
        if began is None or began.tzinfo is None or began >= written:
            return False
    return True


def verdict_lines(
    waiting: str | None, before: list[Item] | None, bucket: list[Item] | None = None
) -> list[str]:
    """What earlier resolutions of a group's signature say about it now: its fix is in
    flight on `waiting`, or it came back after the resolutions in `before` -- each fix
    tried listed under it -- or its open rows in `bucket` all ran code older than the
    last of them (`predates`), or nothing."""
    if waiting:
        return [
            f"  PENDING on {waiting} -- its fix has not merged yet, so these rows are the "
            "defect still on the default branch: nothing to do until it lands"
        ]
    if not before:
        return []
    times = f"{len(before)} resolution" + ("s" if len(before) > 1 else "")
    last = before[-1]
    if predates(bucket or [], last):
        lines = [
            f"  PREDATES the last of {times} -- every open row's run began before "
            f"{resolved_at(last)}, when it was resolved ({last.fields.get('note', '')}), so "
            "it ran the code before that fix and says nothing about whether it held: check "
            "the fix is on the default branch, then retire these rows"
        ]
    else:
        lines = [
            f"  RECURRED after {times} -- last: {last.fields.get('note', '')} -- that fix "
            "did not hold; fix the cause so it cannot come back"
        ]
    tried = fixes_tried(before)
    if len(tried) > TRIED_SHOWN:
        older = tried[:-TRIED_SHOWN]
        lines.append(
            f"    ...    {len(older)} older fix(es) since {older[0][0]}: grep the ledger for "
            f"ref={older[0][2][0]}"
        )
    for when, pr, refs, note in tried[-TRIED_SHOWN:]:
        more = f" +{len(refs) - REFS_SHOWN} more" if len(refs) > REFS_SHOWN else ""
        shown = " ".join(refs[:REFS_SHOWN])
        lines.append(f"    tried  {when}  pr={pr or '-'}  refs {shown}{more} -- {note}")
    return lines


def ledger_file(root: Path | None = None) -> Path:
    """The shard this tool *writes* to -- this machine's own.

    `$DEVKIT_DIR` first, for the reason `workspace-status.events_line` documents: every
    writer resolves the ledger to the permanent checkout, so from a box the local
    `logs/` is a directory nothing has ever written to.

    A resolution is an event like any other, so it lands here rather than in the shard
    holding the row it retires. That is what keeps the pooled directory conflict-free:
    no machine ever writes to another's file. `expand_like` is what makes it correct --
    see `load`.
    """
    return harness_events.ledger_path(root) or (REPO_ROOT / harness_events.LEDGER)


def ledger_files(root: Path | None = None) -> list[Path]:
    """Every shard this tool *reads*: this machine's, and any other machine's beside it."""
    return harness_events.ledger_paths(root) or [REPO_ROOT / harness_events.LEDGER]


# Each peer's own shard as `ledger_mirror.py` last copied it over SSH, beside the
# checkout's `logs/` rather than in it, so `harness_events.ledger_paths` never reads one
# as this machine's or a pool's. `DRAINS` says, per shard name, whether that peer's own
# fix pass works its ledger: one with `devkit.fixPass` off, or whose Claude Code login
# is refused, drains nothing, and its rows waited for a fixer no PC sent (fleet audit
# 2026-12-11: alex-pc's 7a4bf8a5, desktop-b9fc8vp's 76 rows).
PEERS_DIR = harness_events.LEDGER_DIR / "peers"
DRAINS = "drains.json"
VERDICT_EVENTS = (RESOLVED_EVENT, REOPENED_EVENT)


def peers_dir(root: Path | None = None) -> Path | None:
    """Where the peers' shards are mirrored, beside the ledger root; None without one."""
    base = harness_events.ledger_root(root)
    return base / PEERS_DIR if base is not None else None


# The files a peer's rows cite, which live only on that peer: a sweep on this PC once
# fetched b5cea047's transcript and every `logs/failed/` artifact over `ssh` by hand
# (65830821). `ledger_mirror.py` copies them beside the shard, under
# `PEER_FILES/<shard stem>/<cited_key>`, and `peer_items` names the copy in `MIRROR_FIELD`.
# `evidence` stays as the peer wrote it: `session_friction.outdated` re-judges a row from
# its whole transcript, and a mirrored window of one must never pass for it.
CITED_FIELDS = ("evidence", "artifact")
PEER_FILES = "files"
MIRROR_FIELD = "mirror"
TRANSCRIPTS = "transcripts"


def cited_path(value: str) -> str:
    """The path a cited field names, without a transcript's `#L<line>`."""
    path, sep, line = value.strip().rpartition("#L")
    return path if sep and line.isdigit() else value.strip()


def cited_key(value: str) -> str | None:
    """Where a cited file is kept in a peer's mirror, as a relative posix path, or None.

    A file under a checkout's `logs/` keeps its path below `logs/`; a Claude Code
    transcript keeps its path below `.claude/projects/`, under `TRANSCRIPTS`. Nothing else
    is mirrored, and no key can climb out of the folder it is kept in.
    """
    parts = PureWindowsPath(cited_path(value)).parts
    lowered = [part.lower() for part in parts]
    rest: tuple[str, ...] = ()
    prefix: tuple[str, ...] = ()
    for at in range(len(lowered) - 1, -1, -1):
        if lowered[at] == "logs":
            rest = parts[at + 1 :]
            break
        if lowered[at] == "projects" and at > 0 and lowered[at - 1] == ".claude":
            rest, prefix = parts[at + 1 :], (TRANSCRIPTS,)
            break
    if not rest or any(p in (".", "..") or ":" in p or "*" in p for p in rest):
        return None
    return "/".join(prefix + rest)


def mirrored(where: Path, shard: str, item: Item) -> list[Path]:
    """The local copies of the files `item`, a row of the peer shard `shard`, cites."""
    folder = where / PEER_FILES / Path(shard).stem
    found = []
    for name in CITED_FIELDS:
        key = cited_key(item.fields.get(name, ""))
        if key and (folder / key).is_file():
            found.append(folder / key)
    return found


def undrained(where: Path) -> set[str]:
    """The mirrored shard names whose peer does not work its own ledger."""
    try:
        said = json.loads((where / DRAINS).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    if not isinstance(said, dict):
        return set()
    return {str(name) for name, drains in said.items() if drains is False}


def not_carried(base: Path) -> set[str]:
    """The registered projects with no checkout beside the ledger's checkout `base`.

    A peer's row about one of these cannot be worked here: 955decdd was desktop-b9fc8vp's
    stalled productivity-tracker adoption, sent at from desktop-ml5f3pj, which carries no
    productivity-tracker tree to cut a worktree from or ship out of, so its session pushed
    by hand from a throwaway clone. A PC that carries the project and drains its own
    ledger files that wait itself. Empty when the registry cannot be read: an unknown
    answer keeps every row, since a row dropped here is one no pass ever sends at.
    """
    try:
        names = project_registry.all_projects(base)
    except (project_registry.RegistryError, OSError):
        return set()
    home = project_registry.projects_root(base)
    return {name for name in names if not (home / name).is_dir()}


def peer_items(root: Path | None = None, peers: bool = False, every: bool = False) -> list[Item]:
    """What the mirrored peer shards add: every resolution and reopening on them, so a
    group a peer retired is retired here too; and, with `peers`, every row of a peer
    that drains nothing (`undrained`) about a project this PC carries (`not_carried`),
    so this machine's pass sends at it. `every` reads every peer's rows as one that
    drains nothing: what a resolution looks its ids up in (`main`)."""
    where = peers_dir(root)
    if where is None:
        return []
    found: list[Item] = []
    try:
        shards = sorted(p for p in where.glob(harness_events.LEDGER_GLOB) if p.is_file())
    except OSError:
        return []
    owed = rows_read(where, shards, peers, every)
    base = harness_events.ledger_root(root)
    elsewhere = not_carried(base) if owed and base is not None else set()
    for path in shards:
        try:
            items = read_items(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            continue
        whole = path.name in owed
        for item in items:
            if not adopted(item, whole, elsewhere):
                continue
            copies = mirrored(where, path.name, item) if whole else []
            if copies:
                item.fields[MIRROR_FIELD] = " ".join(str(p) for p in copies)
            found.append(item)
    return found


def rows_read(where: Path, shards: list[Path], peers: bool, every: bool) -> set[str]:
    """The names of the peer `shards` whose every row is read, not only their verdicts:
    all of them with `every`, those that drain nothing with `peers`, else none."""
    if every:
        return {path.name for path in shards}
    return undrained(where) if peers else set()


def adopted(item: Item, whole: bool, elsewhere: set[str]) -> bool:
    """Whether a peer shard's `item` is read here: a verdict always; any other row only
    from a peer that drains nothing (`whole`) and about a project this PC carries."""
    if item.event in VERDICT_EVENTS:
        return True
    return whole and item.project not in elsewhere


def load(root: Path | None = None, peers: bool = False, every: bool = False) -> list[Item]:
    """Every event on every shard in reach, oldest first; empty when there is none.

    The mirrored peers' shards add what `peer_items` says: their verdicts always, and
    with `peers` the rows of a peer that drains nothing. The readers that send or show
    work ask for those -- the backlog the pass sends at, the triage CLI, a person's steps
    -- and so does a step asking which fix a group has (`fix_loop._history`), never one
    judging a row by this machine's own evidence.

    Reading the union is what makes a pooled ledger work as one backlog rather than as
    two that happen to share a directory. Two consequences are load-bearing:

    - **A group spans machines.** `signature` excludes the host, so one defect hit on
      both is one group, and the `--resolve-like` that retires it expands over *both*
      machines' open rows -- ids are content-addressed per line, so the two copies have
      different ids and nothing else would have connected them.
    - **Order is by stamp, not by file.** Concatenating shards gives file order, which is
      chronological within a shard and meaningless across them; `open_items` reverses
      this for "newest first" and would otherwise interleave two machines' history
      arbitrarily. Stamps are ISO-8601 in UTC, so lexicographic *is* chronological.

    A shard that cannot be read is skipped rather than fatal: a half-synced file is the
    ordinary state of a directory two machines write into, and one unreadable shard must
    not take the whole backlog down with it.
    """
    items: list[Item] = []
    for path in ledger_files(root):
        try:
            items.extend(read_items(path.read_text(encoding="utf-8")))
        except OSError:
            continue
    # A pooled shard and its mirror are one line twice: the id is the line's.
    seen = {item.id for item in items}
    items.extend(item for item in peer_items(root, peers, every) if item.id not in seen)
    items.sort(key=lambda item: item.stamp)
    return items


def resolve(
    ids: list[str], note: str, pr: str = "", root: Path | None = None, resolved: str = ""
) -> list[str]:
    """Record one `triage-resolved` per id. Returns the ids written. `resolved` is when
    the resolution was first made, for one written again (`repoint`)."""
    if not note.strip():
        raise ValueError("a resolution needs a --note saying what fixed it")
    ledger = ledger_file(root)
    written = []
    first = ((RESOLVED_FIELD, resolved),) if resolved else ()
    for one in ids:
        harness_events.record(
            RESOLVED_EVENT,
            (("ref", one), ("pr", pr or "-"), ("note", note), *first),
            root=ledger.parent.parent,
        )
        written.append(one)
    return written


def carried(items: list[Item], old: str, since: str) -> list[tuple[str, str, str]]:
    """`(ref, note, when resolved)` of each standing resolution naming branch `old`,
    written after `since`.

    `since` is when the commit a tree was cut from was made. The ship carries an intent
    off a retired name -- one whose PR merged before the tree was cut -- so a resolution
    naming that name written since can only be this tree's fix, which went out on the
    new one. `fix_verify.relevant` rightly discounts the old PR for it, so without a
    re-point the group sat pending until it was reopened (`agent/fix-harness-ledger-0928`,
    whose #447 merged a day before the three resolutions naming it).
    """
    try:
        cut = _dt.datetime.fromisoformat(since)
    except ValueError:
        return []
    standing = verdicts(items)
    found = []
    for item in items:
        ref = item.fields.get("ref", "")
        if item.event != RESOLVED_EVENT or item.fields.get("pr", "") != old:
            continue
        if standing.get(ref) != (item.event, item.stamp):
            continue
        try:
            written = _dt.datetime.fromisoformat(item.stamp)
        except ValueError:
            continue
        if written >= cut:
            found.append((ref, item.fields.get("note", ""), resolved_at(item)))
    return found


def resolved_at(item: Item) -> str:
    """When a resolution was made: its `resolved=` when a re-point carried it, else its
    own stamp. The row's stamp still orders verdicts; this is what `fix_verify` holds it
    to -- which merges came after it, and which rows were filed while it was in flight."""
    return item.fields.get(RESOLVED_FIELD) or item.stamp


def repoint(old: str, new: str, since: str, root: Path | None = None) -> list[str]:
    """Resolve again on `new` every resolution `carried` finds, keeping when each was
    made; the refs written."""
    written = []
    for ref, note, when in carried(load(root), old, since):
        written += resolve([ref], note or f"carried off {old}", new, root, resolved=when)
    return written


def reopen(ids: list[str], note: str, root: Path | None = None) -> list[str]:
    """Record one `triage-reopened` per id: its resolution did not hold. Returns the ids."""
    ledger = ledger_file(root)
    for one in ids:
        harness_events.record(
            REOPENED_EVENT, (("ref", one), ("note", note)), root=ledger.parent.parent
        )
    return list(ids)


def expand_like(ids: list[str], items: list[Item]) -> list[str]:
    """Every open id sharing a signature with one of `ids`."""
    opened = open_items(items)
    wanted = {i.signature for i in opened if i.id in set(ids)}
    return [i.id for i in opened if i.signature in wanted]


UNKNOWN_ID = "no row on the ledger has this id"


def unmatched(ids: list[str], items: list[Item]) -> list[str]:
    """Why each of `ids` that is not open reached nothing under `--resolve-like`.

    A bare "resolved 0 item(s)" sent a session rereading the whole log to learn its
    group had been retired and refiled under a new id (801ca260). An id is unknown, or
    its row is already resolved -- and then either its signature is open again under
    the group id the log now shows, which is the one to resolve, or nothing of it is."""
    opened = open_items(items)
    open_ids = {i.id for i in opened}
    by_id = {i.id: i for i in items}
    latest = verdicts(items)
    lines = []
    for one in ids:
        if one in open_ids:
            continue
        row = by_id.get(one)
        if row is None:
            lines.append(f"{one}: {UNKNOWN_ID}")
            continue
        state = latest.get(one, ("", ""))
        was = f"already resolved at {state[1]}" if state[0] == RESOLVED_EVENT else "not open"
        now = [i.id for i in opened if i.signature == row.signature]
        if now:
            lines.append(f"{one}: {was}; its group is open again as [{now[0]}] -- resolve that")
        else:
            lines.append(f"{one}: {was}, and nothing with its signature is open")
    return lines


def unmatched_report(ids: list[str], items: list[Item]) -> list[str]:
    """`unmatched`'s lines, and when an id is unknown, whether the ledger read was
    another clone's (`foreign_ledger`)."""
    lines = unmatched(ids, items)
    if any(line.endswith(UNKNOWN_ID) for line in lines):
        lines += [foreign_ledger(harness_events.ledger_root(), own_checkout())]
    return [line for line in lines if line]


def foreign_ledger(base: Path | None, own: Path) -> str:
    """The line saying the ledger read is not this checkout's, or "" when it is. Pure.

    `$DEVKIT_DIR` comes first (`harness_events.ledger_root`), which is right from a box
    and wrong in a session whose own `$DEVKIT_DIR` names another clone: over SSH as
    another user, `--resolve-like` read that user's ledger and answered "no row on the
    ledger has this id" with nothing saying which ledger it had read (db57b3c5)."""
    if base is None or _same_dir(base, own):
        return ""
    return (
        f"read the ledger under {base} ($DEVKIT_DIR), not this checkout's {own}: "
        f"run with DEVKIT_DIR={own} to read that one"
    )


def _same_dir(a: Path, b: Path) -> bool:
    return os.path.normcase(str(a.resolve())) == os.path.normcase(str(b.resolve()))


def own_checkout() -> Path:
    """The checkout this copy runs from, or the one it was cut from when it is a tree."""
    return harness_events.worktree_tiers.git_checkout(REPO_ROOT) or REPO_ROOT


def write_artifact(text: str, root: Path | None = None) -> Path:
    """Persist the backlog, per the failure-artifact rule: fix from a file.

    `root` resolves inside rather than as `root: Path = REPO_ROOT` in the signature: a
    default is bound once at import, so the parameter would keep pointing at the real
    checkout however `REPO_ROOT` is repointed afterwards -- and every test of `main()`
    wrote its fixture backlog over this repo's own `logs/harness-triage.log`, silently,
    while appearing to be pinned to a `tmp_path`.
    """
    path = (root or REPO_ROOT) / ARTIFACT
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read and retire the harness-events backlog.")
    parser.add_argument("--all", action="store_true", help="list resolved items too")
    # `extend`, so a repeated flag adds its ids: with the default `store` the last one
    # alone was kept, and four of a sweep's groups stayed open with nothing said.
    parser.add_argument(
        "--resolve", nargs="+", action="extend", metavar="ID", help="mark these ids resolved"
    )
    parser.add_argument(
        "--resolve-like",
        nargs="+",
        action="extend",
        metavar="ID",
        help="mark these ids and every open item with the same signature resolved",
    )
    parser.add_argument(
        "--agent",
        default="",
        help="only rows this runtime's hooks wrote: claude, codex, or unknown",
    )
    parser.add_argument("--note", default="", help="what fixed it -- required to resolve")
    parser.add_argument("--pr", default="", help="the PR that fixed it, when there is one")
    args = parser.parse_args(argv)

    items = load(peers=True)
    if (args.resolve or args.resolve_like) and (refused := unreadable_pr(args.pr)):
        print(f"harness-triage: {refused}")
        return 2
    if args.resolve or args.resolve_like:
        # Every peer's rows, not only those this PC's pass sends at: a peer's `drains`
        # flips between the pass handing a fixer its id and the fixer resolving it, and
        # 4965658f, desktop-900mt6f's, was then "no row on the ledger has this id".
        lookup = load(peers=True, every=True)
        ids = list(args.resolve or [])
        if args.resolve_like:
            ids += expand_like(list(args.resolve_like), lookup)
        try:
            written = resolve(sorted(set(ids)), args.note, args.pr)
        except ValueError as exc:
            print(f"harness-triage: {exc}")
            return 2
        print(f"harness-triage: resolved {len(written)} item(s): {' '.join(written)}")
        for line in unmatched_report(list(args.resolve_like or []), lookup):
            print(f"harness-triage: {line}")
        items = load(peers=True)

    shown = for_agent(items if args.all else open_items(items), args.agent)
    now = _dt.datetime.now(_dt.UTC)
    pending = pending_groups(items, in_flight_here(items, verified_cache(ledger_file()), now))
    held = held_groups(ledger_file().parent.parent, at_work(now))
    text = render(shown, items, pending, held)
    # The artifact is always the *whole* backlog, whatever the terminal was filtered to:
    # `logs/harness-triage.log` is what the next session reads, and one written under a
    # `--agent` filter would read as "this is everything" while hiding the other runtime.
    path = write_artifact(render(open_items(items), items, pending, held))
    # A resolution owes its one line: twelve in a call buried theirs in 56 KB (4f483cb6).
    if not (args.resolve or args.resolve_like):
        print(text, end="")
    still = open_items(items)
    print(f"harness-triage: {count_line(still, pending, awaiting_person(still))} -- {path}")
    return 0


def count_line(
    items: list[Item],
    pending: Mapping[tuple[str, str, str, str], str],
    awaiting: Mapping[tuple[str, str, str, str], str] | None = None,
) -> str:
    """`N open`, plus how many more wait on a fix's merge or on a person -- the pass's own
    split (`fix_backlog.ledger_failure`), so a sweep ends at the number the pass acts on."""
    awaiting = awaiting or {}
    person = sum(1 for i in items if i.signature in awaiting)
    held = sum(1 for i in items if i.signature in pending and i.signature not in awaiting)
    parts = [f"{len(items) - held - person} open"]
    if held:
        parts.append(f"{held} pending an unmerged fix")
    if person:
        parts.append(f"{person} awaiting a person")
    return ", ".join(parts)


if __name__ == "__main__":
    utf8_console.pin()
    sys.exit(main())
