#!/usr/bin/env python3
"""The channels back from a session: the stamp a dispatch leaves, and what came of it.

The fix pass learned a session's outcome only from the gate. A fixer that stopped with
"cannot be done", or a background session that died on a permission prompt, left a
ledger entry and nothing else, and the record read "already dispatched" for as long as
the entry stood. Files under the worktree's ignored `logs/` close that:

- `logs/fix-dispatch.json`, written by the pass when it opens a session in a worktree:
  the ledger key and problem the dispatch was recorded under, so anything from that
  tree can be matched back to the decision it answers, whatever branch the tree is on.
- `logs/fix-blocked.md`, written by the fixer instead of an intent when it cannot
  finish. The pass marks the ledger entry blocked and escalates it as a finding
  (`fix_budget.budget`), then files the report away so it is read once.
- `logs/friction.md`, which any session may write: one line per thing the harness cost
  it turns. The pass files each line on the harness-defect ledger.
- No outcome at all: a stamped tree with no intent, no report and a transcript gone
  quiet (`session_state`) is a session that died, which frees its dispatch at once --
  or, last heard from before the machine started (`booted_at`), one a restart killed.

`agent_trees` is the walk both this and `ship_intent.find_intents` make: every
worktree of every registered checkout, through `git worktree list`, so a box, a
`--worktree` checkout and the static checkout on a task branch are all found the same
way. Stdlib plus this repo's modules. Tested in `tests/test_fix_reports.py`.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import re
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_worktrees as aw
import machine_clock
import sweep

STAMP_FILE = Path("logs") / "fix-dispatch.json"
# What a background launch was given and answered (`record_launch`): the evidence of a
# session that never started, which otherwise lived only in the pass's own output.
LAUNCH_FILE = Path("logs") / "fix-launch.json"
BLOCKED_FILE = Path("logs") / "fix-blocked.md"
FRICTION_FILE = Path("logs") / "friction.md"
# The mark of a tree the fix pass cut for a fixer, which makes its PR the pass's own to
# close (`ship_intent.pass_owned`). Only what the pass authored carries it.
ORIGIN_FILE = Path("logs") / "fix-origin"
CHECKOUT = Path(__file__).resolve().parents[1]
# The message a refused intent was being shipped with, set aside by the pass at
# dispatch (`ship_intent.set_aside`) where the fixer it sent can reuse it.
REFUSED_FILE = Path("logs") / "ship-intent.refused.md"
# What a session leaves when it is done one way or another. The intent names are
# `ship_intent`'s; spelled here because that module imports this one.
OUTCOME_FILES = (
    Path("logs") / "ship-intent.md",
    Path("logs") / "ship-intent.shipped.md",
    Path("logs") / "ship-state.json",
    BLOCKED_FILE,
    Path("logs") / "fix-blocked.filed.md",  # the report once the pass has read it
)

# How much of a report reaches the record: one line's worth, not the essay.
REASON_LIMIT = 400
# A launch's diagnosis is a status page, not a line: `claude daemon status` is ~800 chars.
DIAGNOSIS_LIMIT = 2000

# The refusals of Claude Code's `claude --worktree` isolation guard, in its own words, of
# its PowerShell tool's protected-path check (9a2a5478: an `rm` inside `docker exec`), and
# of its built-in `rm` check (b945aedf: a target built from variables).
CLAUDE_CODE_GUARD = re.compile(
    r"too complex to verify|stays? inside the worktree|cannot be shown not to be git|"
    r"isolated in the worktree|worktree isolation guard|protected from removal|"
    r"Dangerous rm operation",
    re.I,
)

# A Markdown list item, the shape a friction file's entries take when it marks them.
LIST_ITEM = re.compile(r"^(?:[-*+]|\d+[.)])\s")
# Every marker an entry opens on, nested ones too -- and nothing past them: stripped as a
# set of characters, `- 2026-10-10, desktop-ml5f3pj:` lost its date and kept the comma.
MARKERS = re.compile(r"^(?:(?:[-*+]|\d+[.)])\s+)+")

# A dispatched session with no transcript this long after its stamp never started; one
# whose transcript has been quiet this long, with nothing left behind, has ended. Both
# well past a permission prompt a person might still answer in a tab.
START_GRACE = _dt.timedelta(minutes=30)
QUIET_AFTER = _dt.timedelta(minutes=90)
# How long a session whose process is still up may be quiet on a background task it
# started. Longer than the wait `owner_presence.rule` tells one to make for a free PC,
# which `QUIET_AFTER` was not (807cd4ac); bounded, so a hung task cannot hold a tree.
TASK_HOLD = _dt.timedelta(hours=3)
CLAUDE_PROJECTS = Path.home() / ".claude" / "projects"

GitFor = Callable[[Path], Callable[..., object]]


def stamp(
    tree: Path,
    key: str,
    what: str,
    now: _dt.datetime | None = None,
    problem: str = "",
    agent: str = "claude",
) -> Path:
    """Mark the tree with the key this dispatch is recorded under.

    A report left by an earlier session in the same tree is cleared with it: read
    against the new key, it would mark this dispatch blocked before its session had
    started.
    """
    when = (now or _dt.datetime.now(_dt.UTC)).isoformat(timespec="seconds")
    path = tree / STAMP_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    (tree / BLOCKED_FILE).unlink(missing_ok=True)
    (tree / LAUNCH_FILE).unlink(missing_ok=True)
    payload = {"key": key, "what": what, "when": when, "problem": problem, "agent": agent}
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def unstamp(tree: Path) -> None:
    """Take back `stamp`, for a dispatch the pass itself gave up before its launch: left,
    it reads as a session that never started and is filed as one."""
    (tree / STAMP_FILE).unlink(missing_ok=True)


def note_on_stamp(tree: Path, field: str, value: str) -> None:
    """Add `field` to the tree's stamp, so a verdict about this dispatch is reached once."""
    payload = read_stamp(tree)
    if payload:
        payload[field] = value
        text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
        (tree / STAMP_FILE).write_text(text, encoding="utf-8")


# The stamp field naming the issue a dispatch was sent at, in the tree's own repository:
# the tracker issue of a scheduled workflow. Written by `fix-prs.dispatch_fresh`, read by
# `closing_line` when the tree's PR opens.
CLOSES = "closes"


def closing_line(tree: Path) -> str:
    """`Closes #N` for the issue this tree's dispatch named, or "".

    Only what the pass itself sent the session at: an issue a fixer merely mentions is
    not one its PR solves, and GitHub closes whatever a closing keyword names on merge.
    """
    number = str(read_stamp(tree).get(CLOSES, "")).strip()
    return f"Closes #{number}" if number.isdigit() else ""


def inherit_origin(tree: Path, home: Path | None = None) -> bool:
    """Copy `home`'s `ORIGIN_FILE` -- by default this script's own checkout, a fixer's
    tree when a fix-pass session runs its copy -- into `tree`; whether it had one.

    A fix-pass session that cuts a sibling tree -- a devkit sweep fixing a carameli file
    -- is doing fixer work there too, so that PR should merge itself once green. The
    sweep's prompt said to copy the mark and one did not, so carameli #395 waited on a
    person. `agent-worktree.py new` calls this, so nobody has to remember it.
    """
    mark = (home or CHECKOUT) / ORIGIN_FILE
    if not mark.is_file():
        return False
    target = tree / ORIGIN_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(mark.read_text(encoding="utf-8"), encoding="utf-8")
    return True


def filed(relative: Path) -> Path:
    """Where `file_away` keeps `relative`: what a finding's evidence names."""
    return relative.with_name(f"{relative.stem}.filed{relative.suffix}")


def file_away(tree: Path, relative: Path) -> None:
    """`logs/x.md` onto the end of `logs/x.filed.md`: read once, kept for whoever looks.

    Appended, not replaced: every finding filed from an earlier copy names this file as
    its evidence, and a replace would take those lines away from under it.
    """
    source = tree / relative
    if not source.is_file():
        return
    with (tree / filed(relative)).open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(source.read_text(encoding="utf-8").rstrip("\n") + "\n")
    source.unlink()


# `claude --bg`'s banner: `backgrounded · d55ca143`, then the commands that take the id.
_BACKGROUNDED = re.compile(r"^backgrounded\W+([0-9a-f]{6,})\b", re.MULTILINE)


def launched_session(stdout: str) -> str:
    """The short session id a background launch printed; "" when it printed none."""
    match = _BACKGROUNDED.search(stdout)
    return match.group(1) if match else ""


def record_launch(tree: Path, argv: list[str], done: object, diagnosis: str = "") -> None:
    """Keep what a background launch was given and what it answered, for `launch_line`.

    A session that never started was filed with its tree alone, and a sweep grepped
    transcripts for nine calls to learn the launcher had swallowed its prompt (3728bf21).
    The prompt, the last argument, is kept as its length: its words are the stamp's.
    `diagnosis` -- what the launcher's service said of itself -- is evidence only, kept
    out of `launch_line` so the finding's detail stays the same across recurrences.
    `session` is the id `claude agents`, `logs` and `attach` take, lifted out of the
    launcher's banner so nothing has to parse it again to reach this tree's session.
    """
    shown = [*argv[:-1], f"<prompt: {len(argv[-1])} chars>"] if argv else []
    tail = {
        name: str(getattr(done, name, "") or "")[-REASON_LIMIT:] for name in ("stdout", "stderr")
    }
    payload = {"argv": shown, "returncode": getattr(done, "returncode", None), **tail}
    session = launched_session(str(getattr(done, "stdout", "") or ""))
    if session:
        payload["session"] = session
    if diagnosis:
        payload["diagnosis"] = diagnosis[-DIAGNOSIS_LIMIT:]
    path = tree / LAUNCH_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _launch_record(tree: Path) -> dict:
    try:
        record = json.loads((tree / LAUNCH_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


def launch_argv(tree: Path) -> list[str]:
    """The command line `tree`'s session was launched with; none where nothing says."""
    argv = _launch_record(tree).get("argv")
    return [str(word) for word in argv] if isinstance(argv, list) else []


def launch_refused(tree: Path) -> bool:
    """This dispatch's launcher exited non-zero; `stamp` clears an older record."""
    record = _launch_record(tree)
    return bool(record) and record.get("returncode") not in (0, None)


# What `claude --bg` says, exiting 1, in a checkout Claude Code was never told to trust.
# Trust is held per checkout, not inherited from a trusted folder above it: the first
# fixer sent at productivity-tracker, generated that afternoon under a trusted
# `vs-code`, was refused on 2026-10-28 and filed twice, as a failed dispatch and as a
# session that never started (10a9810d, 18e737b9). Accepting the prompt is a person's.
UNTRUSTED_SAID = "Workspace not trusted"


def untrusted(said: str) -> bool:
    """Whether a launcher's words are its refusal of an untrusted checkout."""
    return UNTRUSTED_SAID in said


TRUST_KEY = "hasTrustDialogAccepted"


def claude_config() -> Path:
    """Where Claude Code keeps the answer to its trust prompt, per directory: `.claude.json`
    under `CLAUDE_CONFIG_DIR` when that is set, as Claude Code reads it, else in home."""
    base = os.environ.get("CLAUDE_CONFIG_DIR", "")
    return (Path(base) if base else Path.home()) / ".claude.json"


def trust(checkout: Path, config: Path | None = None) -> bool:
    """Answer Claude Code's trust prompt yes for `checkout`, as a person running `claude`
    there would, and say whether it is trusted now.

    It was a person's step -- "run `claude` in <checkout> once and accept the trust
    prompt" -- that stood on the tray for eight passes, for checkouts the pass itself
    registered. Only a git checkout is answered for, and nothing is written over a config
    that cannot be read. The rest of the file is kept, and the write is a rename, so a
    session reading it sees the old file or the new one. A running Claude Code that
    rewrites the file from its own copy can drop the answer; the next pass finds the
    checkout untrusted again and answers again."""
    path = config or claude_config()
    if trusted(checkout, path):
        return True
    if not (checkout / ".git").exists():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    projects = data.get("projects")
    if not isinstance(projects, dict):
        projects = data["projects"] = {}
    key = checkout.as_posix()
    entry = projects.get(key)
    projects[key] = {**(entry if isinstance(entry, dict) else {}), TRUST_KEY: True}
    scratch = path.with_name(f"{path.name}.devkit-{os.getpid()}.tmp")
    try:
        scratch.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        os.replace(scratch, path)
    except OSError:
        scratch.unlink(missing_ok=True)
        return False
    return trusted(checkout, path)


def trusted(checkout: Path, config: Path | None = None) -> bool:
    """Whether Claude Code holds a yes to its trust prompt for `checkout` itself.

    Its own yes covers the session trees cut under it; a parent's does not. This read
    once took 'C:/Users/alexa/vs-code' accepted as covering every checkout beside devkit,
    and Claude Code 2.1.330 refused four sessions in host-scripts, which had no entry of
    its own, while the pass called it trusted. A file that cannot say is not a yes:
    the hold this feeds (`fix_send._untrusted`) lasts while a refusal is open, and the
    person's documented step of resolving that group still ends it."""
    try:
        text = (config or claude_config()).read_text(encoding="utf-8")
        projects = json.loads(text).get("projects")
    except (OSError, ValueError, AttributeError):
        return False
    if not isinstance(projects, dict):
        return False
    accepted = {
        Path(key)
        for key, entry in projects.items()
        if isinstance(entry, dict) and entry.get(TRUST_KEY) is True
    }
    return checkout in accepted


def launch_untrusted(tree: Path) -> bool:
    """This dispatch's launcher refused the tree's checkout as untrusted (`untrusted`)."""
    record = _launch_record(tree)
    return launch_refused(tree) and untrusted(
        f"{record.get('stdout') or ''}\n{record.get('stderr') or ''}"
    )


def launch_line(tree: Path) -> str:
    """The launch record as one line of a finding's detail; "" when there is none."""
    record = _launch_record(tree)
    if not record:
        return ""
    said = " ".join(str(record.get("stderr") or record.get("stdout") or "").split())
    return f"launcher exited {record.get('returncode')}" + (f": {said[-160:]}" if said else "")


def read_stamp(tree: Path) -> dict:
    try:
        loaded = json.loads((tree / STAMP_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


# `harness_triage.PERSON_STEP`, spelled here because that module's readers import this
# one; a test holds the two equal, as `collectors.PERSON_STEP` is held.
PERSON_STEP = "a person's step:"
# The same marker as `fix_prompts.STOP` can spell it: no quote crosses a `wt` line, so
# the prompt names this one and `blocked_reason` reads it as `PERSON_STEP`. Unmarked,
# three data-lake fixers each stopped on one admin step and a fourth was due (31f7fe5f).
PROMPT_PERSON_STEP = "Person step:"


def blocked_reason(tree: Path) -> str:
    """The report's text as one line, cut to `REASON_LIMIT`; "" when there is none.

    A person's step is kept whole and the text before it is what gets cut: the step is
    a command someone pastes, and a cut one is worse than none. The host-scripts
    repoint fixer of 2026-11-22 found its admin command cut mid-word at 400 and spent
    four calls rewording the report to fit."""
    try:
        text = (tree / BLOCKED_FILE).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    words = " ".join(line.strip().lstrip("#").strip() for line in text.splitlines()).split()
    joined = " ".join(words)
    if PERSON_STEP not in joined:
        joined = joined.replace(PROMPT_PERSON_STEP, PERSON_STEP, 1)
    head, marker, step = joined.partition(PERSON_STEP)
    if not marker or len(joined) <= REASON_LIMIT:
        return joined[:REASON_LIMIT]
    tail = f"{marker}{step}"
    room = max(REASON_LIMIT - len(tail) - 1, 0)
    return f"{head[:room].rstrip()} {tail}".lstrip()


# The line a blocked report carries when its fix is another PR's merge, in any repository,
# or another site answering again. A github.com URL that is no PR is neither: it answers
# whatever became of the issue or run it names, so it would end the wait at once.
PR_URL = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+")
WAITS_LINE = re.compile(
    rf"^\W*Waits on:\W*({PR_URL.pattern}|https://(?!(?:www\.)?github\.com\b)[^\s`<>()*\"']+)",
    re.M | re.I,
)


def waits_on(tree: Path) -> str:
    """The PR or site the tree's blocked report says its fix waits on; "" for neither.

    f7c4e5db: ibkr_trader #116 needed columns only data-lake #66 adds, still open. Its
    fixer stopped correctly and the pass escalated that to the devkit session, which can
    no more merge #66 than the fixer could -- and resolving it sent a fresh fixer at the
    same wall. A wait is not a defect: the pass holds the problem until that PR closes.
    A site's outage is the same wait, on the URL that must answer (`fix_waits`).
    """
    return _waits_in(tree / BLOCKED_FILE)


def _waits_in(report: Path) -> str:
    """The last PR or site `report` says it waits on: a filed report is appended to."""
    try:
        text = report.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    found = WAITS_LINE.findall(text)
    return found[-1].rstrip(".,;:") if found else ""


def waited_on(tree: Path) -> str:
    """`waits_on`, whether or not the fix pass has filed the report away: what the
    after-merge queue, which reads the tree on its own clock, asks of its session's."""
    return waits_on(tree) or _waits_in(tree / filed(BLOCKED_FILE))


def agent_trees(
    root: Path, projects: list[str], git_for: GitFor = sweep.git_for
) -> Iterator[tuple[str, Path, str]]:
    """`(project, tree, branch)` for every worktree of every checkout on disk.

    A detached tree yields an empty branch. A checkout git cannot list is passed over:
    a missing or broken one is somebody else's report.
    """
    for project in projects:
        project_dir = root / project
        if not project_dir.is_dir():
            continue
        listed = git_for(project_dir)("worktree", "list", "--porcelain")
        if getattr(listed, "returncode", 1) != 0:
            continue
        for path, branch in aw.parse_worktree_list(str(getattr(listed, "stdout", "") or "")):
            yield project, Path(path), branch


# --- what the trees say beyond a report ---------------------------------------------------


@dataclass(frozen=True)
class Tree:
    """One agent worktree and what it carries for the pass."""

    project: str
    path: Path
    branch: str
    stamp: dict
    friction: tuple[str, ...]


def _entries(path: Path) -> tuple[str, ...]:
    """A friction file's entries, one per line: headings and blanks dropped, list
    markers stripped; empty when there is no file. In a file that lists its entries
    (`LIST_ITEM`), a line that is not an item is a label or a wrapped tail, never an
    entry: b25fcfe9 was `supervise-fix-pass`, the bare line over two bulleted reports,
    filed as a third.

    Whole, never cut to `REASON_LIMIT`: a line ends with what fixed it and the
    `fixed on this branch` that settles it (`fixed_here`), so a cut dropped exactly that
    half -- 2d0bc76f was filed open against a fix already merging on #435. The ledger's
    own `harness_events.FIELD_LIMITS` is the ceiling on what reaches the file."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ()
    kept = [line.strip() for line in text.splitlines()]
    kept = [line for line in kept if line and not line.startswith("#")]
    if any(LIST_ITEM.match(line) for line in kept):
        kept = [line for line in kept if LIST_ITEM.match(line)]
    lines = (MARKERS.sub("", line).strip() for line in kept)
    return tuple(line for line in lines if line)


def friction_lines(tree: Path) -> tuple[str, ...]:
    """The tree's `logs/friction.md` entries this tree has not already had filed, less
    any about Claude Code's own guards (`CLAUDE_CODE_GUARD`).

    A session writes the file whole, and once the pass has filed it away the next write
    carries the old lines again: a174d816's line was filed twice from one tree, and the
    second filing reopened a group already retired with its fix as a recurrence.

    The guard is not devkit's (`.claude/rules/engineering.md` says so, and carries the
    spellings that pass it). Written into a friction file, one still became a group a
    sweep could retire only with that same note (ced1c085).
    """
    seen = set(_entries(tree / filed(FRICTION_FILE)))
    return tuple(
        line
        for line in _entries(tree / FRICTION_FILE)
        if line not in seen and not CLAUDE_CODE_GUARD.search(line)
    )


# How a session says it fixed what a friction line reports, in the tree that wrote it:
# the spelling `fix_prompts.FINISH` and `.claude/ship-intent.md` ask for, and its near variants.
FIXED_HERE = re.compile(r"\bfixed (?:it )?(?:on|in) this (?:branch|tree)\b", re.I)


def fixed_here(line: str) -> bool:
    """Whether a friction line says its own session fixed it on the tree's branch.

    Such a line is filed settled by that branch (`Finding.settles_with`) rather than open:
    three of 0927-3's lines said so, were filed open, and sent a second fixer at fixes
    already in review on #429. `fix_verify` reopens the row if the branch never merges.
    """
    return bool(FIXED_HERE.search(line))


def read_trees(root: Path, projects: list[str], git_for: GitFor = sweep.git_for) -> list[Tree]:
    """Every agent worktree with its stamp and friction, walked once for the whole pass."""
    return [
        Tree(project, tree, branch, read_stamp(tree), friction_lines(tree))
        for project, tree, branch in agent_trees(root, projects, git_for)
    ]


def transcript_dir(tree: Path, projects_root: Path | None = None) -> Path:
    """Where Claude Code keeps the transcripts of sessions started in `tree`."""
    return (projects_root or CLAUDE_PROJECTS) / re.sub(r"[^A-Za-z0-9]", "-", str(tree))


def _mtime(path: Path) -> _dt.datetime | None:
    try:
        return _dt.datetime.fromtimestamp(path.stat().st_mtime, _dt.UTC)
    except OSError:
        return None


def last_spoke(path: Path) -> _dt.datetime | None:
    """When a transcript's session last did anything: its last record with a `timestamp`.

    Not the file's mtime -- `claude stop` appends `last-prompt` and `cost-state` rows,
    which carry none, to a session that has already ended, and the mtime then held its
    tree as busy for `QUIET_AFTER`. Only the file's tail is read; a tail holding no dated
    record (one enormous last line) falls back to the mtime, which errs towards busy.
    """
    tail = _tail(path)
    if tail is None:
        return None
    for line in reversed(tail):
        try:
            record = json.loads(line)
            when = _dt.datetime.fromisoformat(str(record["timestamp"]).replace("Z", "+00:00"))
        except (ValueError, KeyError, TypeError):
            continue
        if when.tzinfo:
            return when
    return _mtime(path)


TAIL_BYTES = 256 * 1024


def _tail(path: Path) -> list[str] | None:
    """The lines in a transcript's last `TAIL_BYTES`, or None where it cannot be read."""
    try:
        with path.open("rb") as handle:
            handle.seek(max(0, path.stat().st_size - TAIL_BYTES))
            return handle.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return None


# What Claude Code puts on the reply it writes for a session whose stored login the API
# refused, a reply reading "Login expired" and asking for /login. On 2026-10-18 five dispatched fixers in a
# row said that and nothing else, and each was filed as a dead fixer of its own -- the
# ledger ones naming their fresh branch, so three groups -- whose own fixer then died the
# same way (2621edbf, 5eae232b, 8c96282b, b50ced67, 742cfe40). social-scraper #90's and
# #91's sends also spent the day's Dependabot cap doing it.
LOGIN_REFUSED = "authentication_failed"


def login_refused(path: Path) -> bool:
    """Whether a transcript's last reply is Claude Code saying its login was refused."""
    for line in reversed(_tail(path) or []):
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("type") == "assistant":
            return bool(record.get("isApiErrorMessage")) and record.get("error") == LOGIN_REFUSED
    return False


# What Claude Code files as a reply it could not get because the API was unreachable:
# "API Error: Can't reach the API server -- check your internet or DNS (ENOTFOUND)".
API_UNREACHABLE = "connection_failed"


def api_unreachable(path: Path) -> bool:
    """Whether a transcript's last reply is Claude Code failing to reach the API at all."""
    for line in reversed(_tail(path) or []):
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("type") == "assistant":
            return bool(record.get("isApiErrorMessage")) and (
                record.get("apiError") == API_UNREACHABLE
            )
    return False


# What Claude Code records when a `UserPromptSubmit` hook refuses a session's prompt: a
# `system` row whose `promptSubmitEnding` is this kind, and whose content opens with
# `HOOK_REFUSED_SAID` and then names the hook and what it printed. On 2026-12-01 twenty
# dispatched fixers in eight projects ended that way, before a single reply, because the
# machine's user settings wired `task_slug.py` from a checkout this user cannot read --
# each filed as `fixer-no-outcome` against its fresh branch (2a1ea923, 31ba56f2 and 18 more).
HOOK_REFUSED = "blocked_by_hook"
HOOK_REFUSED_SAID = "operation blocked by hook"


def hook_refusal(path: Path) -> str:
    """The hook's own line -- its command and what it printed -- when a transcript ends on a
    hook refusing the prompt before any reply; "" otherwise."""
    for line in reversed(_tail(path) or []):
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        if record.get("type") == "assistant":
            return ""
        if record.get("type") == "system":
            said = refused_by_hook(record)
            if said:
                return said
    return ""


def refused_by_hook(record: dict) -> str:
    """The hook's line from a `system` row recording a prompt a hook refused, else ""."""
    content = record.get("content")
    content = content if isinstance(content, str) else ""
    ending = record.get("promptSubmitEnding")
    kind = ending.get("ending", {}).get("kind") if isinstance(ending, dict) else None
    if kind != HOOK_REFUSED and HOOK_REFUSED_SAID not in content.split("\n", 1)[0]:
        return ""
    lines = [part.strip() for part in content.splitlines()[1:] if part.strip()]
    said = lines[0] if lines and not lines[0].startswith("Original prompt:") else ""
    return said[:300] or "a UserPromptSubmit hook refused the prompt"


def newest_transcript(tree: Path, projects_root: Path | None = None) -> Path | None:
    dated = [
        (when, path)
        for path in transcript_dir(tree, projects_root).glob("*.jsonl")
        if (when := last_spoke(path))
    ]
    return max(dated)[1] if dated else None


def started_at(path: Path) -> _dt.datetime | None:
    """When a transcript's session began: its first record's own `timestamp`.

    Not the file's mtime -- every session in a tree appends to its own file, so the
    newest file is whoever spoke last, which in the first supervised run was the
    interactive session sharing the tree rather than the fixer the pass had stamped.
    """
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            for _, line in zip(range(50), handle, strict=False):
                stamp = _TIMESTAMP.search(line)
                if stamp:
                    return _dt.datetime.fromisoformat(stamp.group(1).replace("Z", "+00:00"))
    except (OSError, ValueError):
        return None
    return None


_TIMESTAMP = re.compile(r'^\{.*?"timestamp":\s*"([0-9T:.+\-Z]+)"')
# A session starts a beat after the pass stamps its tree; a clock this far off still counts.
STAMP_SKEW = _dt.timedelta(seconds=5)


def session_transcript(
    tree: Path, since: _dt.datetime, projects_root: Path | None = None
) -> Path | None:
    """The first transcript started in `tree` at or after `since`: the dispatched session's."""
    started = [
        (when, path)
        for path in transcript_dir(tree, projects_root).glob("*.jsonl")
        if (when := started_at(path)) and when >= since - STAMP_SKEW
    ]
    return min(started)[1] if started else None


def active_transcript(
    tree: Path, now: _dt.datetime, projects_root: Path | None = None
) -> Path | None:
    """A transcript in `tree` written within `QUIET_AFTER`: someone is working there now."""
    newest = newest_transcript(tree, projects_root)
    touched = last_spoke(newest) if newest else None
    return newest if touched and now - touched <= QUIET_AFTER else None


# A background task a session started, and the notification that it ended. Read as
# text, not parsed: both are in the transcript verbatim, a JSON escape or two aside.
# The second wording is a foreground call Claude Code took out of the foreground. Both are
# held to the start of a result: a session reading another's transcript, or these tests,
# quotes them inside one, and 1223-7's finished tree was held from shipping by seven
# tasks it had only read about. A call that printed before it was moved is named by the
# record's own field, whose quotes a quotation escapes.
_TASK_LAUNCHED = re.compile(
    r'(?:"(?:content|text)":\s?"Command (?:running in background with ID: |'
    r'[^"\\]{0,60}?moved to the background \(ID: )|"backgroundTaskId":\s?")([A-Za-z0-9_-]+)'
)
_TASK_NOTIFIED = re.compile(r"<task-id>([A-Za-z0-9_-]+)</task-id>")
# A task the session ended itself with `TaskStop` sends no notification: the record of
# that call is all that says it is over (1c591e27). Unescaped quotes, so not a quotation.
_TASK_STOPPED = re.compile(
    r'"toolUseResult":\s?\{"message":\s?"Successfully stopped task: ([A-Za-z0-9_-]+)'
)


def pending_tasks(path: Path) -> frozenset[str]:
    """The background tasks a transcript's session launched that have neither reported
    back nor been stopped by it."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return frozenset()
    over = {*_TASK_NOTIFIED.findall(text), *_TASK_STOPPED.findall(text)}
    return frozenset(set(_TASK_LAUNCHED.findall(text)) - over)


def waiting(transcript: Path | None, now: _dt.datetime, live: frozenset[str] = frozenset()) -> bool:
    """`transcript` spoke recently and still has a background task out.

    A session that ends its turn on "the tests will notify me" is idle to `claude
    agents` and has its intent written, and the pass shipped 0929-7 mid-test that way
    (8d2f56f5). The bound is what lets a session stopped mid-task count as gone again:
    `TASK_HOLD` for one of `live`, the sessions whose process is known to be up
    (`bg_sessions.live_ids`), and `QUIET_AFTER` for any other.
    """
    touched = last_spoke(transcript) if transcript else None
    if transcript is None or touched is None:
        return False
    bound = TASK_HOLD if transcript.stem in live else QUIET_AFTER
    return now - touched <= bound and bool(pending_tasks(transcript))


def awaiting_task(tree: Path, now: _dt.datetime, projects_root: Path | None = None) -> bool:
    """Whether the session the tree's stamp sent is still waiting on a background task."""
    payload = read_stamp(tree)
    if not payload or payload.get("dead"):
        return False
    try:
        sent = _dt.datetime.fromisoformat(str(payload.get("when", "")))
    except ValueError:
        return False
    return waiting(session_transcript(tree, sent, projects_root), now)


WORKING = "working"
DONE = "done"
NEVER_STARTED = "never started"
NO_OUTCOME = "ended without an outcome"
# Killed by the machine going down, not by anything the session did: on 2026-09-30 the
# operator powered off mid-pass, and the three fixers then at work were filed as three
# `fixer-no-outcome` defects (4dc413a1, 9201a08f, e2feebab) and two of them spent their
# PRs' one blind attempt, escalating #480 and #482 as `blind-evidence`.
INTERRUPTED = "stopped by a restart"
# Refused at its first turn because Claude Code's login had lapsed (`login_refused`): like
# a restart, nothing the session did, so its send is taken back.
LOGGED_OUT = "logged out"
# Refused by its launcher because the checkout is untrusted (`launch_untrusted`): the
# machine's setup again, not the session's, and a person's to take.
UNTRUSTED = "refused as an untrusted workspace"
# Ended on a reply it could not get because the API was unreachable (`api_unreachable`):
# the machine's network, not the session. On 2026-11-12 four ledger fixers in a row died
# this way during a night without DNS, each filed as `fixer-no-outcome`, so like a
# restart its send is taken back and nothing is filed.
OFFLINE = "cut off from the API"
# Refused its prompt by a `UserPromptSubmit` hook (`hook_refusal`): the machine's settings,
# not the session, which never got to reply -- so, like a lapsed login, its send is taken
# back and the hook is filed once, for a person.
HOOK_BLOCKED = "refused its prompt by a hook"
DEAD = (NEVER_STARTED, NO_OUTCOME, INTERRUPTED, LOGGED_OUT, UNTRUSTED, OFFLINE, HOOK_BLOCKED)


def booted_at(now: _dt.datetime | None = None) -> _dt.datetime | None:
    """When this machine last started, or None where it cannot say.

    No session's process outlives a restart, so one last heard from before it is over,
    however recently. Windows counts the tick from boot through sleep and hibernation,
    which a session does survive; Linux's `/proc/uptime` does the same. Elsewhere this
    says nothing, and a session is judged by its silence alone, as before.
    """
    now = now or _dt.datetime.now(_dt.UTC)
    seconds = _uptime()
    return None if seconds is None else now - _dt.timedelta(seconds=seconds)


def _uptime() -> float | None:
    return machine_clock.uptime()


def _restarted(last: _dt.datetime, booted: _dt.datetime | None, now: _dt.datetime) -> bool:
    """The machine started between `last` and `now`: whatever ran at `last` is gone."""
    return booted is not None and last < booted <= now


def _unheard(tree: Path, sent: _dt.datetime, now: _dt.datetime, booted: _dt.datetime | None) -> str:
    """The state of a session that has said nothing since it was sent."""
    # The grace is for a session starting, not one its launcher refused: 0927-2's
    # held every ledger send for two iterations while the backlog grew.
    if launch_refused(tree):
        return UNTRUSTED if launch_untrusted(tree) else NEVER_STARTED
    if _restarted(sent, booted, now):
        return INTERRUPTED
    return NEVER_STARTED if now - sent > START_GRACE else WORKING


def _with_outcome(transcript: Path | None, now: _dt.datetime, live: frozenset[str]) -> str:
    """`DONE`, unless the outcome was written before the session's last background task
    came back: then it is not the session's last word, and stopping it as finished
    (`bg_sessions`) would cut the task off."""
    return WORKING if waiting(transcript, now, live) else DONE


def session_state(
    tree: Path,
    now: _dt.datetime,
    projects_root: Path | None = None,
    booted: _dt.datetime | None = None,
    live: frozenset[str] = frozenset(),
) -> tuple[str, str]:
    """`(state, transcript)` of the session the tree's stamp sent.

    `DONE` once it left an intent or a report and has no background task still out,
    `WORKING` while its transcript moves (or it is still inside `START_GRACE`, or it is
    one of `live` and `waiting` on a background task), one of
    `DEAD` otherwise: `LOGGED_OUT` when its last reply was the login's refusal,
    `OFFLINE` when it was the API being unreachable, `HOOK_BLOCKED` when a hook refused
    its prompt before any reply,
    `UNTRUSTED` when its launcher refused the checkout as untrusted, and
    `INTERRUPTED` when the machine started (`booted`, from `booted_at`) after the session
    was last heard from, with no wait. `""` for a tree with no
    stamp, one already judged dead, or a session this cannot see -- only Claude Code
    keeps a transcript here, and a Codex tab is watched by the person who opened it.
    """
    payload = read_stamp(tree)
    if (
        not payload
        or payload.get("dead")
        or not str(payload.get("agent", "claude")).startswith("claude")
    ):
        return "", ""
    try:
        sent = _dt.datetime.fromisoformat(str(payload.get("when", "")))
    except ValueError:
        return "", ""
    transcript = session_transcript(tree, sent, projects_root)
    if any((_mtime(tree / name) or sent) > sent for name in OUTCOME_FILES):
        return _with_outcome(transcript, now, live), str(transcript or "")
    touched = last_spoke(transcript) if transcript else None
    if transcript is None or touched is None or touched < sent:
        return _unheard(tree, sent, now, booted), ""
    state = _heard(transcript, touched, now, booted)
    if state == NO_OUTCOME and waiting(transcript, now, live):
        state = WORKING
    return state, str(transcript)


def _heard(
    transcript: Path, touched: _dt.datetime, now: _dt.datetime, booted: _dt.datetime | None
) -> str:
    """The state of a session that has spoken since it was sent, and left no outcome."""
    # Judged at once rather than after `QUIET_AFTER`: the session is over on that reply.
    if login_refused(transcript):
        return LOGGED_OUT
    if api_unreachable(transcript):
        return OFFLINE
    if hook_refusal(transcript):
        return HOOK_BLOCKED
    if _restarted(touched, booted, now):
        return INTERRUPTED
    return NO_OUTCOME if now - touched > QUIET_AFTER else WORKING
