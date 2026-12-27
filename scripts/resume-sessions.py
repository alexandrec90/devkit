#!/usr/bin/env python3
"""Reopen Claude and/or Codex sessions, one tab each: by default, what you last closed.

Backs the workspace-level VS Code task "Agents: Resume Recent Sessions".

**The task is a checklist that opens already ticked, the way a browser reopens its tabs.**
`--write-menu` draws it: the sessions that closed together last are ticked, and recent
ones are listed beneath them for adding (`closed_sessions.py` owns what "closed together"
means and where it is recorded). With no record of a close, the `DEFAULT_COUNT` most
recent are ticked instead. `--sessions` receives what was left ticked; run by hand, with
neither, `--count` still takes the most recent slice this file was first written for.

The list cannot be drawn by the extension behind every other live picker here, because
`shellCommand.execute` has no way to pre-tick a row. So it takes two inputs: that
extension's one-row stage runs `--write-menu` and takes its own answer unasked, then
`rioj7.command-variable` draws the file it wrote, with `clearStorage` so that the ticks
are this list's rather than the last click's. The stage answers with the agents the list
holds, which is what scopes the model question that follows.

**Scope-blind on purpose.** Every other agent task in this workspace starts from a
checkout: it asks which project, and the answer bounds what it can touch. Picking up
yesterday's work is the opposite shape — what you want back is the last few *sessions*,
wherever they happened to run, and a session's directory is a fact about it rather than
a question to answer. Three of the last few may be in one repo and another in an
ephemeral box that no picker lists (boxes are absent from the workspace file by design,
so `${input:project}` could not offer one). So this reads the selected agents' transcript
stores, which know every session's directory, and takes no project argument at all. When
both agents are selected, they are merged before the recency limit is applied: "last 10"
means ten sessions total, regardless of which agent owns them.

Recency is the transcript's **mtime**, not a timestamp parsed out of it: the store
appends to a session's file for as long as the session lives, so the file's mtime is its
last activity, and reading it costs one syscall instead of a megabyte of JSON. Only the
head of each transcript is parsed, for the two things the filename does not carry — the
working directory and the opening prompt, which becomes the tab title.

The tabs are laid out **oldest first** in the Windows Terminal already open, so reading
left to right walks forward through the day; `wt_args` owns both halves, over the same
`agent_tabs.tab_argv` a *fresh* session opens in.

Three kinds of transcript are deliberately skipped, and each would otherwise displace a
real session out of the requested set:

- **Claude sidechains.** A subagent's transcript is a session file like any other and is
  written more recently than the parent that spawned it. `--resume` on one reopens a
  subagent's context, which is never what "resume my last session" means.
- **Fixer sessions.** The fix pass dispatches a batch of them every run, in either CLI,
  and they finish on their own; a desk that ran one pass overnight would otherwise open
  only fixers in the morning. One is known by its opening prompt, which always begins
  with `fix_prompts.ROLE` -- the sentence the pass uses to tell the session what it is --
  or, for the watchdog's rescue of the pass itself, with that rescue's own opening.
- **A directory that is gone.** A reaped box takes its checkout with it; `--resume`
  keyed to that directory has nothing to reopen. These are reported by name rather
  than passed over silently — a session you remember working in, missing from the
  list, should say why.

**The CLIs are updated in the gap before the tabs open**, which is the one moment on
this machine when that is possible at all: an update replaces the binary a running agent
is executing, so the nightly pass in `global-tools.py` steps over any agent that is up,
and on a desk where a window is nearly always open it steps over them most nights. Here
the answer is different by construction — you are about to open the sessions, so they are
not open yet. Only the agents being resumed are touched (`--agent codex` never moves
`claude`), any that is somehow already running is still skipped, and `--no-update` opts
out. `agent_clis.py` owns the pass and the reasoning; this module owns only the moment.

It runs before `wt.exe` rather than after, and blocks: launching first would hand the new
tabs the old binary and then rewrite it underneath them. The cost is a few seconds of
"updating…" before the tabs appear, and it is the price of them being current.
`--list` and `--dry-run` stay read-only, so neither updates anything.

Pure helpers are unit-tested in `tests/test_resume_sessions.py`; `main` is the thin
subprocess shell around them.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_clis
import agent_tabs
import closed_sessions
import picker_rows
import task_input
import wt_profile
from agent_models import NOTHING_PICKED, Launch, add_arguments
from fix_prompts import ROLE

# The update stage, taken as an argument so a test of the launch path cannot spawn a real
# updater by forgetting to stub one. `agent_clis.run_pass` is its only production value.
AgentPass = Callable[..., agent_clis.Report]

DEFAULT_COUNT = 4
SUPPORTED_AGENTS = ("claude", "codex")

# The checklist: at most this many rows below the ticked ones, found by parsing at most
# `MENU_SCAN` of the newest transcripts. The whole store takes ten seconds to parse, the
# quick-pick is a person watching an empty box, and fixers are most of any recent stretch.
OTHER_ROWS = 20
MENU_SCAN = 120

# How much of a transcript to parse. The working directory and the first prompt are both
# in its opening records; everything after that is turns, and a long session's file runs
# to megabytes. Two limits rather than one because either can be hit first: a transcript
# whose opening records are enormous pasted attachments, and one that opens with hundreds
# of tiny hook lines.
HEAD_BYTES = 262_144
HEAD_LINES = 400

TITLE_MAX = 44

# The tab title reaches wt.exe, which re-parses its own command line and treats `;` as
# the tab separator and `"` as quoting. A prompt containing either would silently
# rearrange the window, so the title is reduced to a safe character class rather than
# escaped. Control characters go for the same reason.
_UNSAFE_TITLE_RE = re.compile(r'[;"\x00-\x1f]+')

# Injected wrappers that are user-role records but not something anyone typed:
# `<command-name>` for a slash command's expansion, `<local-command-stdout>` for its
# output, `<system-reminder>` for harness context. A session whose first *typed* prompt
# is preceded by any of these must still be titled by that prompt.
_WRAPPED_RE = re.compile(r"<(command-[a-z-]+|local-command-[a-z]+|system-reminder)>", re.I)

# How a message from another session is wrapped: the line after this tag is what it said.
_RELAYED_TAG = "<cross-session-message"

# Codex persists these as user-role input blocks before the first thing the human
# typed. They are context, not a useful tab title.
_CODEX_CONTEXT_PREFIXES = ("# AGENTS.md instructions", "<environment_context>")

# How an unattended fix session's prompt opens: the role sentence of every fix-pass
# prompt, and the watchdog's rescue of the pass itself (`fix-pass-watchdog.rescue_prompt`,
# spelled here because that script is loaded by no one; a test pins the two together).
# `ROLE`'s first sentence only: the rest has been reworded before, and a fixer transcript
# from before a rewording is still a fixer. `Session.prompt` is the prompt's first line.
FIXER_OPENINGS = (ROLE.partition(". ")[0] + ".", "The scheduled fix pass itself is failing (")


@dataclass(frozen=True)
class Session:
    """One resumable agent session."""

    agent: str  # which CLI owns the transcript and must resume it
    session_id: str  # what the chosen agent's resume command takes
    cwd: Path  # where it ran — resume semantics are directory-sensitive
    prompt: str  # its opening prompt, for the tab title
    mtime: float  # last activity, from the transcript file


# --- reading the transcript store -------------------------------------------


def sessions_root(agent: str, config_dir: str | None = None) -> Path:
    """Where the chosen agent keeps its session transcripts.

    Both CLIs honour a config-home environment variable. A machine that moved either
    store would otherwise get "no sessions found" while the sessions exist elsewhere.
    """
    if agent == "claude":
        base = config_dir or os.environ.get("CLAUDE_CONFIG_DIR", "")
        return (Path(base) if base else Path.home() / ".claude") / "projects"
    base = config_dir or os.environ.get("CODEX_HOME", "")
    return (Path(base) if base else Path.home() / ".codex") / "sessions"


def head_records(
    path: Path, max_bytes: int = HEAD_BYTES, max_lines: int = HEAD_LINES
) -> list[dict]:
    """The opening JSON records of a transcript, as far as the read limits allow.

    Unparseable lines are skipped rather than fatal: the store is append-only and the
    last line of a *live* session's file can be half-written at the moment it is read.
    """
    records: list[dict] = []
    read = 0
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for count, line in enumerate(handle):
                read += len(line)
                if count >= max_lines or read > max_bytes:
                    break
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    record = json.loads(stripped)
                except (json.JSONDecodeError, ValueError):
                    continue
                if isinstance(record, dict):
                    records.append(record)
    except OSError:
        return []
    return records


def is_sidechain(records: list[dict]) -> bool:
    """Whether these records open a subagent's transcript.

    Read from the FIRST record carrying the flag, not from any of them: a parent session
    that spawned a subagent has sidechain records of its own further in, and `any()` over
    the head would throw the parent away along with it.
    """
    for record in records:
        if "isSidechain" in record:
            return bool(record["isSidechain"])
    return False


def _block_text(message: object) -> str:
    """The typed text of a user message; "" for tool results and other non-prose."""
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            block.get("text", "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        )
    return ""


def claude_first_prompt(records: list[dict]) -> str:
    """The first thing a human typed in this session, or "" if there is none.

    "" is what marks a session as **not worth resuming**: a transcript with no typed
    prompt is one that was opened and abandoned, and it is written recently enough to
    take one of the four slots from a session that has something in it.
    """
    for record in records:
        if record.get("type") != "user" or record.get("isMeta") or record.get("isSidechain"):
            continue
        for line in _block_text(record.get("message")).splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith("<") and not _WRAPPED_RE.search(stripped):
                return stripped
    return ""


def relayed_prompt(records: list[dict]) -> str:
    """What another session asked this one, or "" if none did.

    A session started by `SendToProject` opens on a message nobody typed, flagged `isMeta`
    like any other injection, and may never hear from a person at all. It is still a tab
    with work in it: read as unprompted, an open megabyte session was silently dropped.
    """
    for record in records:
        if record.get("type") != "user":
            continue
        lines = [line.strip() for line in _block_text(record.get("message")).splitlines()]
        opening = next((i for i, text in enumerate(lines) if text.startswith(_RELAYED_TAG)), -1)
        if opening >= 0:
            return next((t for t in lines[opening + 1 :] if t and not t.startswith("<")), "")
    return ""


def parse_claude_session(path: Path) -> Session | None:
    """One Claude transcript as a `Session`, or None when it is not resumable.

    None covers every reason at once — unreadable, a sidechain, no working directory
    recorded, never prompted — because each means the same thing to the caller and none
    is worth a message of its own. A *missing directory* is the one exception, handled a
    level up where it can be reported by name.
    """
    records = head_records(path)
    if not records or is_sidechain(records):
        return None
    cwd = next((str(r.get("cwd") or "") for r in records if r.get("cwd")), "")
    prompt = claude_first_prompt(records) or relayed_prompt(records)
    if not cwd or not prompt:
        return None
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    # The filename, not the records' `sessionId`: the filename is the key `--resume`
    # looks up, and a transcript copied or renamed by hand would disagree.
    return Session(agent="claude", session_id=path.stem, cwd=Path(cwd), prompt=prompt, mtime=mtime)


def codex_first_prompt(records: list[dict]) -> str:
    """The first human input in a Codex rollout, excluding injected workspace context."""
    for record in records:
        if record.get("type") != "response_item":
            continue
        payload = record.get("payload")
        if not isinstance(payload, dict) or payload.get("type") != "message":
            continue
        if payload.get("role") != "user" or not isinstance(payload.get("content"), list):
            continue
        for block in payload["content"]:
            if not isinstance(block, dict) or block.get("type") != "input_text":
                continue
            text = str(block.get("text") or "").strip()
            if not text or text.startswith(_CODEX_CONTEXT_PREFIXES):
                continue
            return next((line.strip() for line in text.splitlines() if line.strip()), "")
    return ""


def parse_codex_session(path: Path) -> Session | None:
    """One Codex rollout as a `Session`, or None when it is not resumable."""
    records = head_records(path)
    meta = next((r.get("payload") for r in records if r.get("type") == "session_meta"), None)
    if not isinstance(meta, dict):
        return None
    session_id = str(meta.get("id") or meta.get("session_id") or "")
    cwd = str(meta.get("cwd") or "")
    prompt = codex_first_prompt(records)
    if not session_id or not cwd or not prompt:
        return None
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    return Session(agent="codex", session_id=session_id, cwd=Path(cwd), prompt=prompt, mtime=mtime)


def is_fixer(session: Session) -> bool:
    """Whether the fix pass dispatched this session rather than a person opening it."""
    return session.prompt.startswith(FIXER_OPENINGS)


def transcripts(root: Path, agent: str, session_id: str = "") -> list[Path]:
    """The chosen agent's transcript files, `session_id` narrowing them to one session."""
    if not root.is_dir():
        return []
    if agent == "claude":
        return list(root.glob(f"*/{session_id or '*'}.jsonl"))
    return list(root.rglob(f"rollout-*{session_id}.jsonl"))


def parse_session(path: Path, agent: str) -> Session | None:
    """One transcript as a `Session`, by whichever parser owns that agent's format."""
    return parse_claude_session(path) if agent == "claude" else parse_codex_session(path)


def collect(root: Path, agent: str) -> list[Session]:
    """Every resumable session for the chosen agent, in no particular order."""
    found = (parse_session(path, agent) for path in transcripts(root, agent))
    return [session for session in found if session is not None and not is_fixer(session)]


def find_session(root: Path, agent: str, session_id: str) -> Session | None:
    """One session by id, reading only its own transcript; None when it is not resumable."""
    found = (parse_session(path, agent) for path in transcripts(root, agent, session_id))
    return next((s for s in found if s is not None and not is_fixer(s)), None)


def picked_ids(value: str) -> list[tuple[str, str]]:
    """The checklist's `<agent>:<id>,...` answer as pairs.

    Empty for nothing ticked, and for the row a store with no sessions draws, whose value
    has no colon because it names none.
    """
    pairs = (part.partition(":") for part in value.split(","))
    return [(agent, session_id) for agent, colon, session_id in pairs if colon]


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def recent_sessions(
    roots: Mapping[str, Path], skip: set[str], limit: int = OTHER_ROWS, scan: int = MENU_SCAN
) -> list[Session]:
    """Up to `limit` resumable sessions, newest first, leaving out the ids in `skip`.

    Sorted on the mtime before anything is parsed, so the cost is `scan` transcripts and
    not the store's whole history. A session outside the scan is reachable by `--count`.
    """
    paths = [(path, agent) for agent, root in roots.items() for path in transcripts(root, agent)]
    paths.sort(key=lambda item: _mtime(item[0]), reverse=True)
    found: list[Session] = []
    for path, agent in paths[:scan]:
        session = parse_session(path, agent)
        if session is None or session.session_id in skip or is_fixer(session):
            continue
        if session.cwd.is_dir():
            found.append(session)
        if len(found) >= limit:
            break
    return found


# --- choosing which to reopen ------------------------------------------------


def partition(sessions: list[Session]) -> tuple[list[Session], list[Session]]:
    """Split into (live, orphaned) by whether each session's directory still exists."""
    live = [s for s in sessions if s.cwd.is_dir()]
    orphaned = [s for s in sessions if not s.cwd.is_dir()]
    return live, orphaned


def select(sessions: list[Session], count: int = DEFAULT_COUNT) -> list[Session]:
    """The `count` most recent sessions, returned **oldest first**.

    Two sorts rather than one: recency decides *which*, chronology decides the order
    they are laid out in. A single pass would give the newest session the leftmost tab.
    """
    newest = sorted(sessions, key=lambda s: s.mtime, reverse=True)[: max(count, 0)]
    return sorted(newest, key=lambda s: s.mtime)


def tab_title(session: Session) -> str:
    """`<directory> - <opening prompt>`, trimmed to fit a tab and safe for wt.exe."""
    prompt = _UNSAFE_TITLE_RE.sub(" ", session.prompt).strip()
    if len(prompt) > TITLE_MAX:
        prompt = prompt[: TITLE_MAX - 1].rstrip() + "…"
    name = _UNSAFE_TITLE_RE.sub(" ", session.cwd.name).strip() or "session"
    return f"{name} - {prompt}" if prompt else name


def describe(session: Session) -> str:
    """One report line: when it was last active, where it ran, and what it was about."""
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(session.mtime))
    return f"{when}  {tab_title(session)}  [{session.agent}:{session.session_id[:8]}]"


# --- the checklist -----------------------------------------------------------


def menu_row(session: Session, picked: bool, note: str = "") -> dict[str, object]:
    """One checkbox. The extension resolves `${...}` in what it displays, and a prompt is
    free text, so the sequence is broken rather than handed to it."""
    when = time.strftime("%a %d %b %H:%M", time.localtime(session.mtime))
    return {
        "label": tab_title(session).replace("${", "$ {"),
        "value": f"{session.agent}:{session.session_id}",
        "description": note or f"{session.agent.title()}, last active {when}",
        "detail": str(session.cwd).replace("${", "$ {"),
        "picked": picked,
    }


def distinct_labels(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    """Rows whose labels are unique, which the extension requires of a list: two sessions
    opened with one prompt in one directory get their ids to tell them apart."""
    seen: set[object] = set()
    distinct = []
    for row in rows:
        label = row["label"]
        if label in seen:
            row = {**row, "label": f"{label} [{str(row['value']).partition(':')[2][:8]}]"}
        seen.add(label)
        distinct.append(row)
    return distinct


def menu_groups(
    closed: list[Session], recent: list[Session], gone: Sequence[Session] = ()
) -> list[dict[str, object]]:
    """The checklist's option groups, as `optionGroups` loads them from a file.

    With no record of a close the newest few are ticked, which is what the task always
    opened. A session that closed with the rest and has lost its directory keeps a row
    that says so: missing from the list, it would read as forgotten.
    """
    heading = "Open when you last closed"
    ticked = closed
    if not ticked:
        heading = "Most recent (no record of what you last closed)"
        ticked, recent = recent[:DEFAULT_COUNT], recent[DEFAULT_COUNT:]
    if not ticked and not gone:
        row = {"label": "No resumable session was found", "value": "none", "picked": False}
        return [{"label": "Nothing to resume", "options": [row]}]
    newest_first = sorted(ticked, key=lambda s: s.mtime, reverse=True)
    rows = [menu_row(session, True) for session in newest_first]
    rest = [menu_row(session, False, "its directory is gone") for session in gone]
    rest += [menu_row(session, False) for session in recent]
    distinct = distinct_labels(rows + rest)
    groups: list[dict[str, object]] = [{"label": heading, "options": distinct[: len(rows)]}]
    if rest:
        groups.append({"label": "Other recent sessions", "options": distinct[len(rows) :]})
    return groups


def draw_menu(
    path: Path,
    roots: Mapping[str, Path],
    registry: Path | None = None,
    ledger: Path = closed_sessions.LEDGER,
) -> list[str]:
    """Write the checklist to `path`; the agents it lists, for the stage after it.

    A session running now is left out, ticked or otherwise: resuming it opens a second
    window on it. Only Claude is looked up, because only Claude is in the record.
    """
    running = closed_sessions.running_ids(registry)
    batch = closed_sessions.closed_batch(closed_sessions.load_seen(ledger), running)
    found = (find_session(roots["claude"], "claude", key) for key in sorted(batch))
    live, gone = partition([session for session in found if session is not None])
    skip = running | {session.session_id for session in (*live, *gone)}
    recent = recent_sessions(roots, skip)
    groups = menu_groups(live, recent, gone)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(groups, ensure_ascii=False, indent=1), encoding="utf-8")
    listed = {session.agent for session in (*live, *gone, *recent)}
    return [agent for agent in SUPPORTED_AGENTS if agent in listed] or ["claude"]


# --- launching ---------------------------------------------------------------


def resume_args(agent: str, session_id: str, launch: Launch = NOTHING_PICKED) -> list[str]:
    """The agent-specific CLI syntax for resuming one interactive session.

    Both CLIs take the model and effort flags on their resume path, which is why they are
    offered at all: the usual reason to reopen a session is that it needs more of something
    than it got. Asked for per `agent`, because this is the one caller opening a MIXED
    batch from one pick -- `Launch.model_for` owns what that means for the other's tabs.
    """
    flags = launch.flags(agent)
    if agent == "claude":
        return [agent, "--resume", session_id, *flags]
    return [agent, "resume", session_id, *flags]


def wt_args(
    sessions: list[Session], agent: str = "", profile: str = "", launch: Launch = NOTHING_PICKED
) -> list[str]:
    """The wt.exe argument list: one tab per session, each resuming it in its own cwd.

    Each tab is `agent_tabs.tab_argv`, the same tab a fresh session opens in, which owns
    the `-w 0` window, the profile and the `;` escaping. Left here is the part only a
    batch has: one `-w` for the run, and `;` SEPARATORS as their own tokens -- wt parses
    its own command line, and a `;` joined into a neighbour is swallowed by the shell.
    """
    args = ["-w", agent_tabs.WT_WINDOW]
    for index, session in enumerate(sessions):
        if index:
            args.append(";")
        resume = " ".join(resume_args(agent or session.agent, session.session_id, launch))
        args += agent_tabs.tab_argv(tab_title(session), session.cwd, resume, profile)
    return args


def shell_lines(
    sessions: list[Session], agent: str = "", launch: Launch = NOTHING_PICKED
) -> list[str]:
    """The same work as one command per session, for a machine with no Windows Terminal."""
    return [
        f'cd "{s.cwd}" && ' + " ".join(resume_args(agent or s.agent, s.session_id, launch))
        for s in sessions
    ]


# --- entrypoint -------------------------------------------------------------


def _parse_agents(value: str) -> tuple[str, ...]:
    """A CLI agent name or the checkbox picker's comma-separated selection."""
    selected = SUPPORTED_AGENTS if value == "any" else tuple(value.split(","))
    if not selected or any(agent not in SUPPORTED_AGENTS for agent in selected):
        choices = ", ".join((*SUPPORTED_AGENTS, "any"))
        raise argparse.ArgumentTypeError(f"choose one of {choices}, or select both agents")
    # The checkbox extension can return either click order. Canonical order makes the
    # report stable; the global mtime sort, not this order, decides which sessions win.
    return tuple(agent for agent in SUPPORTED_AGENTS if agent in selected)


def update_clis(agents: Sequence[str], agent_pass: AgentPass | None = None) -> None:
    """Run the update pass for `agents` and print its account of itself.

    Reported rather than returned, and never fatal: a failed update is a stale CLI, not a
    reason to withhold the sessions somebody asked for. The exit code belongs to `wt.exe`.
    """
    print(f"\nUpdating {'/'.join(agent.title() for agent in agents)} before opening...")
    report = (agent_pass or agent_clis.run_pass)(agent_clis.select_agents(agents), yes=True)
    for line in report.lines:
        print(line)


def build_parser() -> argparse.ArgumentParser:
    """This script's CLI. Out of `main`, which spent forty lines deciding nothing."""
    parser = argparse.ArgumentParser(
        description="Reopen the most recently active Claude and/or Codex sessions."
    )
    parser.add_argument(
        "--count",
        type=int,
        default=DEFAULT_COUNT,
        help=f"how many sessions to reopen (default {DEFAULT_COUNT})",
    )
    parser.add_argument(
        "--sessions-dir",
        type=Path,
        default=None,
        help="transcript store to read (default: each selected agent's config home)",
    )
    parser.add_argument(
        "--agent",
        dest="agents",
        type=_parse_agents,
        default=("claude",),
        metavar="AGENT",
        help="claude, codex, any, or a comma-separated checkbox selection (default claude)",
    )
    parser.add_argument(
        "--sessions",
        default=None,
        metavar="PICKS",
        help="the checklist's answer, `<agent>:<id>,...`; replaces the --count slice",
    )
    parser.add_argument(
        "--write-menu",
        type=Path,
        default=None,
        metavar="FILE",
        help="write the checklist to FILE, print the one row naming its agents, and stop",
    )
    parser.add_argument(
        "--list", action="store_true", help="print what would be reopened, launch nothing"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="print the wt.exe command line, launch nothing"
    )
    parser.add_argument(
        "--no-update",
        dest="update",
        action="store_false",
        help="skip the CLI update pass that otherwise runs just before the tabs open",
    )
    add_arguments(parser)
    return parser


def write_menu(path: Path, sessions_dir: Path | None) -> int:
    """The checklist's first stage. stdout is a quick-pick here, so one row and no report."""
    roots = {agent: sessions_dir or sessions_root(agent) for agent in SUPPORTED_AGENTS}
    agents = ",".join(draw_menu(path, roots))
    picker_rows.emit([picker_rows.row(agents, "Sessions listed", agents)])
    return 0


def choose(
    args: argparse.Namespace, roots: Mapping[str, Path]
) -> tuple[list[Session], list[Session]]:
    """(what to open, oldest first; what could not be, and is worth naming)."""
    if args.sessions is not None:
        pairs = picked_ids(args.sessions)
        found = (find_session(roots[a], a, key) for a, key in pairs if a in roots)
        live, orphaned = partition([session for session in found if session is not None])
        return select(live, len(live)), orphaned
    sessions = [session for agent, root in roots.items() for session in collect(root, agent)]
    live, orphaned = partition(sessions)
    selected = select(live, args.count)
    # Only the orphans recent enough to have been candidates. Every reaped box in the
    # store's history would otherwise be listed, and that is most of it.
    cutoff = selected[0].mtime if selected else 0.0
    return selected, [session for session in orphaned if session.mtime >= cutoff]


def report(
    selected: list[Session], stale: list[Session], agents: Sequence[str], launch: Launch
) -> None:
    """What is about to open and what could not, for the terminal the task leaves behind."""
    owners = "/".join(agent.title() for agent in agents)
    print(f"Resuming {len(selected)} {owners} session(s), oldest tab first:")
    print(launch.notes(agents), end="")
    for index, session in enumerate(selected, start=1):
        print(f"  {index}. {describe(session)}")
    if stale:
        print("\nSkipped — the directory is gone (reaped box, moved checkout):")
        for session in sorted(stale, key=lambda s: s.mtime):
            print(f"  {describe(session)} in {session.cwd}")


def main(argv: list[str] | None = None, agent_pass: AgentPass | None = None) -> int:
    # Prompts carry arrows, dashes and emoji; a Windows console is cp1252 and would
    # raise UnicodeEncodeError mid-report rather than printing the sessions it found.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    # Before argparse: `--agent` has a `type=` that would reject the literal
    # `${input:resumeAgents}` a dismissed checkbox list leaves behind, turning a cancel
    # into a usage error. Nothing in front of it would catch it: the task carries no
    # `notify-wrap.py`, and `log-wrap.py` passes the literal through untouched.
    dismissed = task_input.cancelled_inputs(sys.argv[1:] if argv is None else argv)
    if dismissed:
        print(task_input.cancel_report("resume-sessions", dismissed))
        return 0

    parser = build_parser()
    args = parser.parse_args(argv)
    launch = Launch.parse("", args.model, args.effort)

    if args.write_menu:
        return write_menu(args.write_menu, args.sessions_dir)
    if args.count < 1:
        print("resume-sessions: --count must be at least 1", file=sys.stderr)
        return 2
    if args.sessions is not None and not picked_ids(args.sessions):
        print("resume-sessions: nothing was ticked, so nothing was opened")
        return 0

    roots = {agent: args.sessions_dir or sessions_root(agent) for agent in args.agents}
    selected, stale = choose(args, roots)
    if not selected:
        locations = ", ".join(str(root) for root in roots.values())
        print(f"resume-sessions: no resumable sessions found under {locations}", file=sys.stderr)
        return 1

    # The agents actually being opened, whatever was asked: the update below moves only
    # the CLIs about to run, and a tick can leave one out of a list that named both.
    agents = tuple(a for a in SUPPORTED_AGENTS if any(s.agent == a for s in selected))
    report(selected, stale, agents, launch)

    if args.list:
        return 0

    terminal = agent_tabs.find_terminal()
    if not terminal:
        print("\nWindows Terminal (wt.exe) not found; run these yourself:", file=sys.stderr)
        for line in shell_lines(selected, launch=launch):
            print(f"  {line}", file=sys.stderr)
        return 0 if args.dry_run else 1

    command = wt_args(selected, profile=wt_profile.launch_name(), launch=launch)
    if args.dry_run:
        print("\nwt.exe " + subprocess.list2cmdline(command))
        return 0
    if args.update:
        update_clis(agents, agent_pass)
    print(f"\nOpening {len(selected)} tab(s) in the current window{wt_profile.launch_note()}")
    return subprocess.run([terminal, *command], check=False).returncode


if __name__ == "__main__":
    raise SystemExit(main())
