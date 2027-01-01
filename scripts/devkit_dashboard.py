#!/usr/bin/env python3
"""devkit's own dashboard: the fix pass, its fixers, the ledger, and every scheduled job.

Served by the dashboard gateway (`dashboards.py`) like any project's, from the entry
`devkit.dashboards.devkit` in `projects.toml`, so it is up only while someone looks at it
and is redeployed when `main` moves. It replaced the taskbar tray, which could say one
line per job; a page can say what each one did.

**It shows every PC, not the one that serves it.** The fix pass, its fixers, the jobs
and robo QA run on whichever PC took them, so the page that reports one PC reports a
fraction. Each PC answers for its own (`MACHINE_SECTIONS`, `--machine`). The serving PC
asks every other one over ssh, on a thread of its own every `PEER_SECONDS` (`Fleet`, the
same reach `fleet.py` has), and merges every row with the PC it came from. A PC's first
answer comes in two parts, the second with its slow sections (`Fleet.read_peer`). The ledger
needs no asking: each PC's after-merge pass already mirrors its peers' shards here
(`fleet_items`). A PC that stops answering keeps its last answer, marked amber with why,
and one Tailscale shows off is grey, since a PC asleep at night is nothing wrong.

What each PC reads, all of it on that PC. Reading writes nothing but its cache:

| section | source |
| --- | --- |
| fix passes | `logs/fix-pass.history.jsonl`, one line per pass (`fix-pass.HISTORY`) |
| fixer sessions | Claude Code transcripts whose first prompt opens with `ROLE_OPENING` |
| issues fixed / registered | the harness-events ledger (`harness_triage.load`) |
| your steps | that PC's own open ledger rows (`person_steps`) |
| scheduled jobs | the scheduler (`schedule_health`), judged by `schedule_health.problems` |
| job runs | `logs/job-runs.jsonl`, one line per `log-wrap.py` run (`record_run`) |
| collectors | `collectors.status_rows`, and which collectors this PC is told to run (`collectors_config.ASSIGNMENT`) |
| dashboards | `devkit.dashboards` (`dashboards.declared`) and the gateway's state file |
| robo QA | `logs/qa/<project>/state.json`, written by `robo_qa.py` (`qa_state.view`) |
| notices | `logs/notices.jsonl`: what devkit's jobs used to push to a phone or a toast (`notices.view`) |
| resources | `logs/resources.jsonl`, a memory and disk sample every 5 minutes, written by `devkit-resources` (`host_resources.view`) |
| claude logins | `claude auth status` and the credentials file's mtime, at most every 5 minutes (`claude_login.view`) |
| changes | `logs/changes/<project>.json`, every change's trail, written by `change_audit.py`, joined across PCs (`change_fleet.view`) |

**Every other dashboard is linked from here, read off the same registry the gateway
serves from**, so a project's dashboard appears on this page from the moment its entry
lands in `projects.toml`, with nothing per project to vendor or edit here.

**The page can switch a scheduled job on or off and choose which PC runs a collector.**
Each control runs the command a person would type, on the PC it concerns, and the
request only starts it (`dashboard_controls.py`, `POST /api/control`). Its progress is
`controls` in `/api/state`. Nothing else here writes.

**No verdict is made here.** Which job is broken is `schedule_health.problems`', which
collector is `collectors.row`'s, and whether the fixers are stuck is what the pass wrote
down; this only adds how loud each is, as the tray did, so the page and the fix pass
cannot disagree about the same machine.

A fixer's tokens are counted once per API response (`fix-pass-supervise.output_tokens`
says why), and transcripts are summarised once per size and mtime into
`logs/devkit-dashboard.sessions.json`, so a reload reads only what changed. **No request
reads any of it** (`State`): a worker thread re-reads every `CACHE_SECONDS` and a request
hands over its latest, which until the first full read is the cheap one without the
`SLOW` sections, then the same with each PC's login (`State.early`); the page polls until
those arrive. `tests/test_devkit_dashboard_served.py` holds every
request to `[dashboard] budget_ms` in `.devkit.toml`. Codex fixers are not counted: their
transcripts carry no per-response usage to dedupe on.

    devkit_dashboard.py --port N    # serve it: what the gateway runs on a wake
    devkit_dashboard.py --once      # the same state as JSON, on stdout
    devkit_dashboard.py --machine   # this PC's own sections: what a peer answers

Stdlib only, as a script the gateway's console interpreter runs must be. Tested in
`tests/test_devkit_dashboard.py`.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as _dt
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BufferedIOBase
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collectors
import collectors_config
import dashboard_controls
import dashboards
import fix_cycle
import fleet
import harness_triage
import host_resources
import change_fleet
import claude_login
import notices
import qa_state
import schedule_health
import self_retiring
import utf8_console

REPO_ROOT = Path(__file__).resolve().parents[1]
PAGE = Path(__file__).resolve().with_name("devkit_dashboard.html")
HOST = "127.0.0.1"

FIX_HISTORY = Path("logs") / "fix-pass.history.jsonl"
FIX_RECORD = Path("logs") / "fix-pass.log"
JOB_RUNS = Path("logs") / "job-runs.jsonl"
SESSION_CACHE = Path("logs") / "devkit-dashboard.sessions.json"
CLAUDE_PROJECTS = Path.home() / ".claude" / "projects"

# How far back the charts and lists reach, and how often the state is re-read: the
# scheduler query takes a second or two, and the page polls every minute.
DAYS = 14
CACHE_SECONDS = 30
RUNS_SHOWN = 12
PASSES_SHOWN = 48
LISTED = 40
# A transcript left untouched this long is not read at all: the fixers it holds are
# past every chart.
SESSION_WINDOW_DAYS = 30
# A transcript whose first prompt has not come by this record is no fixer's.
HEAD_RECORDS = 40

# `fix_prompts.ROLE`'s first sentence, which opens every fixer's first prompt. Spelled
# here so the page imports none of the pass; a test holds the two together.
ROLE_OPENING = "You are a fixer session, dispatched by the fix pass."
# Where `ROLE` ends and the prompt's own task begins.
ROLE_CLOSING = "this prompt and that file win."

OK, WARN, FAIL = "ok", "warn", "fail"
RANK = {OK: 0, WARN: 1, FAIL: 2}
# Substrings that make a `schedule_health` line red rather than amber; a test holds each
# to a line that module can write.
FAIL_MARKERS = ("last run failed", "disabled")
# Passes in a row owed a fixer with none sent, at work or waiting, before the fixers
# read amber: three hours at the half-hourly schedule.
STUCK_PASSES = 6
DISPATCH = "dispatch"

# `log-wrap.py --always "<label>"` in a registered command line: how a scheduler row is
# joined to the runs `log-wrap.py` recorded under that label.
LABEL = re.compile(r'--always\s+"([^"]+)"')
# `log-wrap.failure_message`: "unattended task 'Scheduled: X' failed".
FAILED_TASK = re.compile(r"task ['\"](.+)['\"] failed")
WORKTREE_SPLIT = re.compile(r"[\\/](?:\.claude[\\/]worktrees|\.worktrees)[\\/]")
BOX_DIR = re.compile(r"[\\/]\.worktrees[\\/]")


# --- reading --------------------------------------------------------------------------


def read_jsonl(path: Path) -> list[dict]:
    """Every object line of `path`, oldest first; empty when it is absent or unreadable."""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    rows = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def parse_stamp(raw: object) -> _dt.datetime | None:
    """An ISO stamp as an aware UTC time; naive ones are taken as UTC. None for junk."""
    text = str(raw or "").strip().replace("Z", "+00:00")
    try:
        when = _dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=_dt.timezone.utc)


def day_of(when: _dt.datetime) -> str:
    return when.astimezone(_dt.timezone.utc).date().isoformat()


def day_axis(now: _dt.datetime, days: int = DAYS) -> list[str]:
    """The last `days` UTC dates, oldest first, ending today."""
    today = now.astimezone(_dt.timezone.utc).date()
    return [(today - _dt.timedelta(days=n)).isoformat() for n in range(days - 1, -1, -1)]


def _iso(when: _dt.datetime | None) -> str:
    return when.isoformat(timespec="seconds") if when else ""


# --- fix passes -----------------------------------------------------------------------


def _stuck(row: dict) -> bool:
    owed = row.get("owed")
    if not isinstance(owed, int) or "working" not in row:
        return False  # written before the pass recorded either: nothing to judge by
    return owed > 0 and not (row.get("sent") or row.get("working") or row.get("waiting"))


def fixers_verdict(history: list[dict]) -> tuple[str, str]:
    """`(level, sentence)` on the fixers, by the newest pass: amber when sends are held
    or a fixer has been owed and unsent for `STUCK_PASSES` passes."""
    if not history:
        return WARN, "no fix pass has run on this machine"
    last = history[-1]
    reasons = harness_reasons(last)
    if reasons:
        return WARN, f"harness red, project sends held: {'; '.join(reasons)}"
    recent = history[-STUCK_PASSES:]
    if len(recent) == STUCK_PASSES and all(_stuck(row) for row in recent):
        return WARN, f"owed a fixer and none sent for {STUCK_PASSES} passes"
    if last.get("mode", "") != DISPATCH:
        return OK, f"mode={last.get('mode', '')}: the pass sends nothing"
    return OK, "clean"


def person_steps(items: list[harness_triage.Item], host: str) -> list[dict]:
    """Each distinct step `host`'s own open rows await a person for, with how many ledger
    groups await it and the command that retires it.

    Read off the ledger, never off what a fix pass wrote down: a PC whose pass is off keeps
    its last one for good. alex-pc's asked for a login on 2026-12-31 that had been taken on
    12-22, and two more PCs repeated a third's from 12-28. And `host`'s rows alone, since a
    copy of another PC's is only as new as the last time it was fetched."""
    mine = (host, harness_triage.harness_events.UNKNOWN_HOST)
    rows = [item for item in harness_triage.open_items(items) if item.host in mine]
    found: dict[str, dict] = {}
    for step in self_retiring.owner_steps(rows, host):
        said, _, then = step.partition(self_retiring.RESOLVE_TAIL)
        entry = found.setdefault(said, {"step": said, "then": then, "count": 0})
        entry["count"] += 1
    return list(found.values())


def count(row: dict, key: str) -> int:
    """`row[key]` when it is a count, else 0: older history lines lack most fields."""
    value = row.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def harness_reasons(row: dict) -> list[str]:
    """Why the pass held project sends, or [] for a clean harness."""
    harness = row.get("harness", "clean")
    if isinstance(harness, list):
        return [str(reason) for reason in harness]
    return [] if harness == "clean" else [str(harness)]


def pass_row(row: dict) -> dict:
    """One history line as the page lists it."""
    return {
        "when": str(row.get("when", "")),
        "mode": str(row.get("mode", "")),
        "sent": [str(s) for s in row.get("sent") or []],
        **{key: count(row, key) for key in ("filed", "backlog", "owed", "held")},
        "working": len(row.get("working") or []),
        "waiting": len(row.get("waiting") or {}),
        "harness": harness_reasons(row),
        "release": str(row.get("release", "")),
    }


def passes_view(
    history: list[dict],
    now: _dt.datetime,
    days: int = DAYS,
    person: list[dict] | None = None,
) -> dict:
    """The fix pass's recent passes, its per-day counts, and its verdict on the fixers,
    beside the steps this PC awaits a person for (`person_steps`)."""
    axis = day_axis(now, days)
    per_day = {day: {"passes": 0, "sends": 0, "filed": 0} for day in axis}
    for row in history:
        when = parse_stamp(row.get("when"))
        bucket = per_day.get(day_of(when)) if when else None
        if bucket is None:
            continue
        bucket["passes"] += 1
        bucket["sends"] += len(row.get("sent") or [])
        bucket["filed"] += count(row, "filed")
    level, said = fixers_verdict(history)
    last = pass_row(history[-1]) if history else None
    # A switched-off fire looked at nothing, so what waits is the last real pass's to say.
    judged = fix_cycle.judged(history)
    sends = [row for row in history if row.get("sent")]
    return {
        "state": level,
        "verdict": said,
        "last": last,
        "last_sent": str(sends[-1].get("when", "")) if sends else "",
        "waiting": dict(judged[-1].get("waiting") or {}) if judged else {},
        "person": list(person or []),
        "recent": [pass_row(row) for row in reversed(history[-PASSES_SHOWN:])],
        "days": [{"day": day, **per_day[day]} for day in axis],
        "record": FIX_RECORD.as_posix(),
    }


# --- fixer sessions -------------------------------------------------------------------


def _text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            str(block.get("text", ""))
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        )
    return ""


def task_of(prompt: str) -> str:
    """The fixer's task: its first prompt with `ROLE` taken off, cut to a sentence or two."""
    body = prompt.split(ROLE_CLOSING, 1)[-1].strip()
    return body[:240] + ("…" if len(body) > 240 else "")


def place_of(cwd: str) -> tuple[str, str]:
    """`(project, tree)` of a session's working directory: the checkout a worktree hangs
    off, and the tree's own name; a checkout itself is its own tree."""
    parts = WORKTREE_SPLIT.split(cwd, 1)
    checkout = re.split(r"[\\/]", parts[0].rstrip("\\/"))[-1]
    if len(parts) == 1:
        return checkout, checkout
    tree = re.split(r"[\\/]", parts[1])[0]
    # A box hangs off the workspace, not a checkout, and is named `<project>--<task>`.
    if BOX_DIR.search(cwd) and "--" in tree:
        return tree.split("--", 1)[0], tree
    return checkout, tree


@dataclass
class Tally:
    """What a transcript has said so far: its usage per API response, its tool calls, its
    failed tool results, and the facts its records carry about the session."""

    usage: dict[str, dict] = field(default_factory=dict)
    calls: set[str] = field(default_factory=set)
    failed: int = 0
    info: dict[str, str] = field(
        default_factory=lambda: dict.fromkeys(
            ("title", "cwd", "branch", "model", "first", "last"), ""
        )
    )

    def note(self, row: dict) -> None:
        """The session facts any record may carry: its title, cwd, branch and clock."""
        info = self.info
        info["title"] = str(row.get("customTitle") or info["title"])
        info["cwd"] = info["cwd"] or str(row.get("cwd") or "")
        info["branch"] = info["branch"] or str(row.get("gitBranch") or "")
        stamp = row.get("timestamp")
        if isinstance(stamp, str) and stamp:
            info["first"] = info["first"] or stamp
            info["last"] = stamp

    def take(self, row: dict, message: dict) -> None:
        """One record after the first prompt. Usage is kept per API response
        (`requestId`, else the message id), the last copy winning, because Claude Code
        repeats a response's usage on every block it writes."""
        content = message.get("content")
        blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
        if row.get("type") == "assistant":
            self.answer(row, message, blocks)
        elif row.get("type") == "user":
            self.failed += sum(
                1 for b in blocks if b.get("type") == "tool_result" and b.get("is_error")
            )

    def answer(self, row: dict, message: dict, blocks: list[dict]) -> None:
        """One assistant record: its model, its response's usage and its tool calls."""
        self.info["model"] = str(message.get("model") or self.info["model"])
        key = str(row.get("requestId") or message.get("id") or "")
        if key and isinstance(message.get("usage"), dict):
            self.usage[key] = message["usage"]
        self.calls.update(str(b.get("id", "")) for b in blocks if b.get("type") == "tool_use")

    def total(self, name: str) -> int:
        return sum(u[name] for u in self.usage.values() if isinstance(u.get(name), int))

    def session(self, prompt: str) -> dict:
        """The fixer session this tally describes, its first prompt being `prompt`."""
        first, last = parse_stamp(self.info["first"]), parse_stamp(self.info["last"])
        project, tree = place_of(self.info["cwd"])
        return {
            "title": self.info["title"],
            "project": project,
            "tree": tree,
            "branch": self.info["branch"],
            "model": self.info["model"],
            "started": _iso(first),
            "ended": _iso(last),
            "minutes": round((last - first).total_seconds() / 60, 1) if first and last else 0,
            "task": task_of(prompt),
            "input": self.total("input_tokens"),
            "cache_write": self.total("cache_creation_input_tokens"),
            "cache_read": self.total("cache_read_input_tokens"),
            "output": self.total("output_tokens"),
            "responses": len(self.usage),
            "calls": len(self.calls),
            "failed_calls": self.failed,
        }


def summarise(records: Iterable[dict]) -> dict | None:
    """One fixer session from its transcript records, or None when it is no fixer's: its
    first prompt, which comes by `HEAD_RECORDS`, opens with `ROLE_OPENING`."""
    tally = Tally()
    prompt = ""
    for n, row in enumerate(records):
        if not prompt and n >= HEAD_RECORDS:
            return None
        found = row.get("message")
        message: dict = found if isinstance(found, dict) else {}
        tally.note(row)
        if prompt:
            tally.take(row, message)
        elif row.get("type") == "user" and not row.get("isSidechain"):
            prompt = _text(message.get("content"))
            if not prompt.startswith(ROLE_OPENING):
                return None
    return tally.session(prompt) if prompt else None


def _records(path: Path) -> Iterable[dict]:
    with path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                yield row


def read_session(path: Path) -> dict | None:
    """`summarise` of one transcript; None for one that is no fixer's or unreadable."""
    try:
        found = summarise(_records(path))
    except OSError:
        return None
    if found is not None:
        found["session"] = path.stem
    return found


def fixer_sessions(
    root: Path,
    cache_path: Path,
    now: _dt.datetime,
    read: Callable[[Path], dict | None] = read_session,
    window_days: int = SESSION_WINDOW_DAYS,
) -> list[dict]:
    """Every fixer session whose transcript changed within `window_days`, newest first.

    A transcript is read again only when its size or mtime moved; the summary, a fixer's
    or None for any other session, is kept in `cache_path` between reads."""
    try:
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    cache = cache if isinstance(cache, dict) else {}
    horizon = now.timestamp() - window_days * 86400
    kept: dict[str, Any] = {}
    found = []
    for path in sorted(root.glob("*/*.jsonl")) if root.is_dir() else []:
        try:
            stat = path.stat()
        except OSError:
            continue
        if stat.st_mtime < horizon:
            continue
        key = [stat.st_size, stat.st_mtime_ns]
        entry = cache.get(str(path))
        if isinstance(entry, dict) and entry.get("key") == key:
            summary = entry.get("session")
        else:
            summary = read(path)
        kept[str(path)] = {"key": key, "session": summary}
        if summary:
            found.append(summary)
    # Best-effort: a cache that cannot be written only means the next read reads again.
    with contextlib.suppress(OSError):
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(kept), encoding="utf-8")
    return sorted(found, key=lambda s: s.get("started", ""), reverse=True)


def sessions_view(sessions: list[dict], resolutions: list[dict], now: _dt.datetime) -> dict:
    """The fixers, each with the ledger items its branch resolved, and tokens per day."""
    axis = day_axis(now)
    per_day = {day: {"sessions": 0, "output": 0, "input": 0} for day in axis}
    listed = []
    for session in sessions:
        tree = session.get("tree") or ""
        fixed = [r for r in resolutions if tree and tree in r.get("pr", "")]
        listed.append({**session, "resolved": len(fixed)})
        started = parse_stamp(session.get("started"))
        bucket = per_day.get(day_of(started)) if started else None
        if bucket is not None:
            bucket["sessions"] += 1
            bucket["output"] += session.get("output", 0)
            bucket["input"] += (
                session.get("input", 0)
                + session.get("cache_write", 0)
                + session.get("cache_read", 0)
            )
    return {"sessions": listed[: LISTED * 2], "days": [{"day": d, **per_day[d]} for d in axis]}


# --- the ledger -----------------------------------------------------------------------


def _ledger_row(item: harness_triage.Item) -> dict:
    return {
        "id": item.id,
        "host": item.host,
        "when": item.stamp,
        "event": item.event,
        "project": item.project,
        "detail": item.detail[:300],
        "cause": item.fields.get("cause", "")[:200],
        "pr": item.fields.get("pr", ""),
        "note": item.fields.get("note", "")[:300],
        "ref": item.fields.get("ref", ""),
    }


def ledger_view(items: list[harness_triage.Item], now: _dt.datetime, days: int = DAYS) -> dict:
    """Issues registered (every triage event) and fixed (every resolution) per day, the
    newest of each, and what is open now by kind."""
    axis = day_axis(now, days)
    per_day = {day: {"registered": 0, "resolved": 0} for day in axis}
    registered, resolved = [], []
    for item in items:
        when = parse_stamp(item.stamp)
        bucket = per_day.get(day_of(when)) if when else None
        if item.event == harness_triage.RESOLVED_EVENT:
            resolved.append(item)
            if bucket is not None:
                bucket["resolved"] += 1
        elif item.event in harness_triage.TRIAGE_EVENTS:
            registered.append(item)
            if bucket is not None:
                bucket["registered"] += 1
    open_now = harness_triage.open_items(items)
    by_kind: dict[str, int] = {}
    for item in open_now:
        by_kind[item.event] = by_kind.get(item.event, 0) + 1
    return {
        "days": [{"day": d, **per_day[d]} for d in axis],
        "registered": [_ledger_row(i) for i in reversed(registered[-LISTED:])],
        "resolved": [_ledger_row(i) for i in reversed(resolved[-LISTED:])],
        "open": [_ledger_row(i) for i in open_now[:LISTED]],
        "open_count": len(open_now),
        "open_by_kind": by_kind,
    }


def job_failures(items: list[harness_triage.Item]) -> dict[str, list[dict]]:
    """`{log-wrap label: its failed-run rows, oldest first}`, with whether each is open."""
    done = harness_triage.resolved_refs(items)
    found: dict[str, list[dict]] = {}
    for item in items:
        if item.event != "scheduled-job-failed":
            continue
        match = FAILED_TASK.search(item.fields.get("message", ""))
        if match:
            found.setdefault(match.group(1), []).append(
                {**_ledger_row(item), "open": item.id not in done}
            )
    return found


# --- scheduled jobs -------------------------------------------------------------------


def severity(line: str) -> str:
    lowered = line.lower()
    return FAIL if any(marker in lowered for marker in FAIL_MARKERS) else WARN


def named_in(line: str, known: frozenset[str]) -> str:
    """The job a `schedule_health` line is about: every line is `<task>: <what>`."""
    name, sep, _rest = line.partition(": ")
    return name if sep and (name.startswith(schedule_health.PREFIX) or name in known) else ""


def verdicts(lines: list[str], known: frozenset[str]) -> dict[str, tuple[str, str]]:
    """`{job: (worst level, its line)}` over `schedule_health.problems`' lines."""
    worst: dict[str, tuple[str, str]] = {}
    for line in lines:
        name = named_in(line, known)
        if not name:
            continue
        level = severity(line)
        if name not in worst or RANK[level] > RANK[worst[name][0]]:
            worst[name] = (level, line.partition(": ")[2])
    return worst


def label_of(command: str) -> str:
    match = LABEL.search(command)
    return match.group(1) if match else ""


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    middle = len(ordered) // 2
    return ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2


@dataclass(frozen=True)
class Machine:
    """What this machine's scheduler and collectors said, as `jobs_view` judges it."""

    jobs: list[schedule_health.Job]
    lines: list[str]
    deliberate: frozenset[str] = field(default_factory=frozenset)
    # `collectors.scheduled_tasks`: {task name: its log} for each scheduled collector.
    tasks: dict[str, str] = field(default_factory=dict)
    # `collectors.status_rows`: (row name, level, detail) for each container collector.
    collector_rows: list[tuple[str, str, str]] = field(default_factory=list)


def scheduler_fields(job: schedule_health.Job) -> dict:
    """What the scheduler itself says of `job`: whether it is on, when it ran and runs
    next, its last result and cadence, and the `log-wrap` label its command runs under."""
    interval = job.interval
    return {
        "enabled": job.enabled,
        "status": job.status,
        "last_run": job.last_run.isoformat(timespec="seconds") if job.last_run else "",
        "next_run": job.next_run.isoformat(timespec="seconds") if job.next_run else "",
        "last_result": job.last_result,
        "every_minutes": round(interval.total_seconds() / 60) if interval else None,
        "event_only": job.event_only,
        "label": label_of(job.command),
    }


def job_view(
    job: schedule_health.Job,
    verdict: tuple[str, str],
    runs: list[dict],
    failures: list[dict],
    now: _dt.datetime,
    tasks: dict[str, str] | None = None,
) -> dict:
    """One scheduled task: the scheduler's view, its last runs, and its failed runs. A
    scheduled collector (one of `tasks`) is shown under its collector name and log."""
    tasks = tasks or {}
    week = now - _dt.timedelta(days=7)
    recent = [f for f in failures if (parse_stamp(f["when"]) or now) >= week]
    seconds = [float(r["seconds"]) for r in runs if isinstance(r.get("seconds"), int | float)]
    collector = job.name in tasks
    return {
        "name": collectors.ROW_PREFIX + job.name if collector else job.name,
        "kind": "collector" if collector else "job",
        "artifact": tasks.get(job.name) or schedule_health.ARTIFACTS.get(job.name, ""),
        "state": verdict[0],
        "detail": verdict[1],
        **scheduler_fields(job),
        "runs": list(reversed(runs[-RUNS_SHOWN:])),
        "median_seconds": round(_median(seconds), 1),
        "failures_7d": len(recent),
        "open_failures": sum(1 for f in failures if f.get("open")),
        "last_failure": failures[-1] if failures else None,
    }


def collector_row(name: str, level: str, detail: str) -> dict:
    """A collector row no scheduler task stands behind."""
    return {
        "name": name,
        "kind": "collector",
        "state": level,
        "detail": detail,
        "artifact": collectors.ARTIFACT.as_posix(),
        "runs": [],
    }


def jobs_view(
    machine: Machine, runs: list[dict], failures: dict[str, list[dict]], now: _dt.datetime
) -> list[dict]:
    """Every scheduled job and collector row, worst first then by name.

    Every job appears, not only the unhealthy ones, and one stood down on purpose is green
    saying so; a scheduled collector this machine should run whose task the scheduler
    lacks is red, since a row that simply vanished would read as nothing to report."""
    known = frozenset(job.name for job in machine.jobs)
    judged = verdicts(machine.lines, known)
    by_label: dict[str, list[dict]] = {}
    for row in runs:
        by_label.setdefault(str(row.get("task", "")), []).append(row)
    found = []
    for job in machine.jobs:
        quiet = "off on purpose (harness-switch)" if job.name in machine.deliberate else ""
        label = label_of(job.command)
        verdict = judged.get(job.name, (OK, quiet))
        found.append(
            job_view(
                job, verdict, by_label.get(label, []), failures.get(label, []), now, machine.tasks
            )
        )
    unscheduled = "not scheduled on this machine -- `collectors.py maintain` registers it"
    found += [
        collector_row(collectors.ROW_PREFIX + name, FAIL, unscheduled)
        for name in sorted(machine.tasks)
        if name not in known
    ]
    found += [collector_row(*row) for row in machine.collector_rows]
    return sorted(found, key=lambda item: (-RANK[item["state"]], item["name"]))


# --- the other dashboards -------------------------------------------------------------

# This page's own entry in `devkit.dashboards`: listed, but not as a link elsewhere.
OWN_DASHBOARD = "devkit"


def dashboard_state(row: object) -> tuple[str, str]:
    """`(level, sentence)` for one dashboard's row in the gateway's state file."""
    if not isinstance(row, dict):
        return WARN, "no gateway has served it on this PC"
    if row.get("error"):
        return FAIL, str(row["error"])
    if not row.get("listening"):
        return WARN, "the gateway is not listening for it"
    if row.get("awake"):
        return OK, "awake"
    return OK, "asleep: opening it wakes it"


def dashboards_view(declared: list[dashboards.Dashboard], notes: list[str], state: dict) -> dict:
    """Every declared dashboard with its URL and what the gateway says of it, in the
    registry's order, and the registry's notes on entries it could not read."""
    rows = state.get("dashboards") if isinstance(state, dict) else None
    rows = rows if isinstance(rows, dict) else {}
    listed = []
    for dashboard in declared:
        row = rows.get(dashboard.project)
        level, said = dashboard_state(row)
        listed.append(
            {
                "project": dashboard.project,
                "url": dashboard.url,
                "state": level,
                "detail": said,
                "awake": isinstance(row, dict) and bool(row.get("awake")),
                "own": dashboard.project == OWN_DASHBOARD,
                "kind": "container" if dashboard.container else "host",
            }
        )
    return {"dashboards": listed, "notes": list(notes)}


def _dashboards(root: Path) -> dict:
    found, notes = dashboards.declared(root)
    return dashboards_view(found, notes, dashboards.read_state(root / dashboards.STATE))


# --- the whole page -------------------------------------------------------------------


# What reading one source can raise: a file or scheduler that will not answer, a record
# of the wrong shape, a section built over another that already failed. Anything else is
# a bug in this module, and re-raises rather than reading as an unreadable source.
SECTION_ERRORS = (
    OSError,
    ValueError,
    LookupError,
    TypeError,
    AttributeError,
    subprocess.SubprocessError,
)


def _section(build: Callable[[], Any]) -> Any:
    """`build()`, or `{"error": why}`: one source that cannot be read must not blank the
    page, and the section that failed says so rather than showing nothing wrong."""
    try:
        return build()
    except SECTION_ERRORS as exc:  # shown on the page, which is its whole report
        return {"error": f"{type(exc).__name__}: {exc}"}


# --- the fleet ------------------------------------------------------------------------

# The sections each PC holds alone and answers for itself (`machine_snapshot`). The ledger
# is not one of them: every PC's after-merge pass already copies its peers' shards here
# (`ledger_mirror.py`), so it is read whole on this PC (`fleet_items`). The dashboards
# section is this PC's gateway, which serves them.
MACHINE_SECTIONS = (
    "passes",
    "fixers",
    "jobs",
    "qa",
    "notices",
    "assignment",
    "resources",
    "logins",
)
# How often each other PC is asked, and how long one may take to answer. A peer's first
# answer can read every new fixer transcript there, and later ones only what changed.
PEER_SECONDS = 120
PEER_TIMEOUT = 300


def fleet_items(root: Path, items: list[harness_triage.Item]) -> list[harness_triage.Item]:
    """`items` and every row of every peer shard mirrored here, each line once, by stamp.

    `harness_triage.load` takes only a peer's verdicts, and its rows only from a peer that
    drains nothing, because that is what this PC's pass may send at. A page showing the
    fleet shows every PC's rows."""
    where = harness_triage.peers_dir(root)
    seen = {item.id for item in items}
    found = list(items)
    try:
        shards = sorted(where.glob(harness_triage.harness_events.LEDGER_GLOB)) if where else []
    except OSError:
        shards = []
    for path in shards:
        try:
            rows = harness_triage.read_items(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            continue
        for item in rows:
            if item.id not in seen:
                seen.add(item.id)
                found.append(item)
    found.sort(key=lambda item: item.stamp)
    return found


def tagged(rows: object, host: str) -> list[dict]:
    """Each row of a section's list, saying which PC it came from."""
    return (
        [{**row, "host": host} for row in rows if isinstance(row, dict)]
        if isinstance(rows, list)
        else []
    )


def summed_days(parts: Iterable[object]) -> list[dict]:
    """Per-day charts added up across PCs: every numeric field of each day's row."""
    totals: dict[str, dict] = {}
    for days in parts:
        for row in days if isinstance(days, list) else []:
            if not isinstance(row, dict) or "day" not in row:
                continue
            total = totals.setdefault(str(row["day"]), {"day": str(row["day"])})
            for key, value in row.items():
                if key != "day" and isinstance(value, int | float) and not isinstance(value, bool):
                    total[key] = total.get(key, 0) + value
    return [totals[day] for day in sorted(totals)]


Parts = list[tuple[str, Any]]


def _readable(parts: Parts, key: str) -> Parts:
    return [(host, part) for host, part in parts if isinstance(part, dict) and key in part]


def pass_verdict(ran: Parts) -> tuple[str, str]:
    """The fixers' colour and sentence from the PCs that have run a pass: the worst
    state, said by the PCs that are not OK, or by all of them when none is loud."""
    if not ran:
        return WARN, "no fix pass has run on any PC"
    loud = [(host, part) for host, part in ran if part.get("state") != OK]
    level = max((part.get("state", OK) for _host, part in ran), key=lambda s: RANK.get(s, 0))
    return level, "; ".join(f"{host}: {part.get('verdict', '')}" for host, part in loud or ran)


def owed_on(said: str, reporter: str, fleet: list[str]) -> tuple[str, list[str]]:
    """`(step, PCs it is owed on)` from one PC's wording of it.

    A PC answers for its own rows, worded bare (`person_steps`). One whose checkout
    predates that also repeats its peers', led by `on <PCs>: `
    (`harness_triage.where_owed`): keyed on the wording, one `claude auth login` on two PCs
    was two rows, each naming the PCs that *read* it (2026-12-18). A bare step that names a
    PC itself says where it is owed already: no PCs beside it."""
    if lead := OWED_LEAD.match(said):
        return said[lead.end() :], lead.group(1).split(", ")
    return said, [] if any(host in said for host in fleet) else [reporter]


# `harness_triage.where_owed`'s lead on a peer's step.
OWED_LEAD = re.compile(r"^on ([^:\s][^:]*): ")


def merged_person_steps(readable: Parts) -> list[dict]:
    """A person's steps across PCs: one row per step, named by the PCs it is owed on.

    Its count is the most any PC saw, never their sum: each PC reads the same pooled
    groups, so a sum counts one group once per PC that reads it."""
    fleet = [host for host, _part in readable]
    steps: dict[str, dict] = {}
    for host, part in readable:
        for step in tagged(part.get("person"), host):
            said, owed = owed_on(str(step.get("step", "")), host, fleet)
            entry = steps.setdefault(said, {**step, "step": said, "count": 0, "hosts": []})
            entry["count"] = max(entry["count"], int(step.get("count") or 0))
            entry["hosts"] = sorted({*entry["hosts"], *owed})
    return list(steps.values())


def silent_steps(
    items: list[harness_triage.Item], others: Mapping[str, Mapping[str, Any]]
) -> Parts:
    """The steps owed on each PC that is off or does not answer and never has since the page
    opened, off this PC's copy of its ledger (`items`, `fleet_items`): a PC nobody can reach
    is where a step goes unseen. One still being asked says nothing yet: its copy can be
    days old, and its own answer is seconds away."""
    return [
        (host, {"person": person_steps(items, host)})
        for host, said in sorted(others.items())
        if not isinstance(said.get("snapshot"), dict) and (said.get("offline") or said.get("error"))
    ]


def merge_passes(parts: Parts) -> Any:
    """Every PC's fix passes as one section. A PC with none on record is left out of the
    verdict: only the PCs that run the pass say anything about the fixers."""
    readable = _readable(parts, "state")
    if not readable:
        return parts[0][1] if parts else dict(PENDING)
    ran = [(host, part) for host, part in readable if part.get("last")]
    level, said = pass_verdict(ran)
    lasts = [{**part["last"], "host": host} for host, part in ran]
    recent = sorted(
        (row for host, part in readable for row in tagged(part.get("recent"), host)),
        key=lambda row: str(row.get("when", "")),
        reverse=True,
    )
    waiting: dict = {}
    for _host, part in readable:
        waiting.update(part.get("waiting") or {})
    return {
        "state": level,
        "verdict": said,
        "last": max(lasts, key=lambda row: str(row.get("when", ""))) if lasts else None,
        "last_sent": max((str(part.get("last_sent") or "") for _h, part in readable), default=""),
        "waiting": waiting,
        "person": merged_person_steps(readable),
        "recent": recent[:PASSES_SHOWN],
        "days": summed_days(part.get("days") for _host, part in readable),
        "record": FIX_RECORD.as_posix(),
        "hosts": [host for host, _part in ran],
    }


def merge_fixers(parts: Parts) -> Any:
    """Every PC's fixer sessions, newest first, and their tokens per day added up."""
    readable = _readable(parts, "sessions")
    if not readable:
        return parts[0][1] if parts else dict(PENDING)
    sessions = sorted(
        (row for host, part in readable for row in tagged(part.get("sessions"), host)),
        key=lambda row: str(row.get("started", "")),
        reverse=True,
    )
    return {
        "sessions": sessions[: LISTED * 2],
        "days": summed_days(part.get("days") for _host, part in readable),
    }


def merge_jobs(parts: Parts) -> Any:
    """Every PC's scheduled jobs, worst first. This PC's own section unread or unreadable
    is shown as it is; another PC whose scheduler could not be read is a row saying so."""
    if not parts or not isinstance(parts[0][1], list):
        return parts[0][1] if parts else dict(PENDING)
    rows: list[dict] = []
    for host, part in parts:
        if isinstance(part, list):
            rows += tagged(part, host)
        elif isinstance(part, dict) and part.get("error"):
            rows.append(
                {
                    "name": "scheduler",
                    "host": host,
                    "kind": "job",
                    "state": WARN,
                    "detail": f"could not be read there: {part['error']}",
                    "runs": [],
                }
            )
    return sorted(
        rows, key=lambda row: (-RANK.get(row.get("state", OK), 0), row["host"], row.get("name", ""))
    )


def merge_qa(parts: Parts) -> Any:
    """Robo QA across PCs: one row per project, from the PC whose round is latest, and
    every PC's open reports."""
    readable = _readable(parts, "projects")
    if not readable:
        return parts[0][1] if parts else dict(PENDING)

    def latest(row: dict) -> tuple[bool, str]:
        last = row.get("last")
        if not isinstance(last, dict):
            last = {}
        return row.get("status") != "idle", str(last.get("at", "") or row.get("since", ""))

    best: dict[str, dict] = {}
    for host, part in readable:
        for row in tagged(part.get("projects"), host):
            name = str(row.get("project", ""))
            if name not in best or latest(row) > latest(best[name]):
                best[name] = row
    reports = sorted(
        (row for host, part in readable for row in tagged(part.get("reports"), host)),
        key=lambda row: str(row.get("at", "")),
        reverse=True,
    )
    return {"projects": [best[name] for name in sorted(best)], "reports": reports}


def merge_notices(parts: Parts) -> Any:
    """Every PC's notices, newest first, each saying which PC kept it. A PC whose
    checkout predates notices answers with none, which is no notice at all."""
    readable = _readable(parts, "notices")
    if not readable:
        errors = [part for _host, part in parts if isinstance(part, dict) and "error" in part]
        return errors[0] if errors else {"notices": [], "attention": 0}
    rows = sorted(
        (row for host, part in readable for row in tagged(part.get("notices"), host)),
        key=lambda row: str(row.get("at", "")),
        reverse=True,
    )
    return {"notices": rows, "attention": sum(bool(row.get("attention")) for row in rows)}


def merge_assignment(parts: Parts) -> dict[str, dict[str, str]]:
    """`{PC: {project: mode}}`: what each PC that reported was told to do with each
    collector (`collectors_config.ASSIGNMENT`). A PC whose checkout predates the section
    is absent, which `collectors_view` reads as not reported."""
    return {
        host: {str(name): str(mode) for name, mode in part.items()}
        for host, part in parts
        if isinstance(part, dict) and "error" not in part and "pending" not in part
    }


def merge_resources(parts: Parts) -> Any:
    """Each PC's memory and disks, one row per PC, worst first. A PC that answered with
    no such section runs a devkit older than the sampler, and its row says so."""
    if not parts:
        return dict(PENDING)
    rows = []
    for host, part in parts:
        if isinstance(part, dict) and "state" in part:
            rows.append({**part, "host": host})
        else:
            said = part.get("error") if isinstance(part, dict) else None
            rows.append(
                {
                    "host": host,
                    "state": "idle",
                    "detail": said or "its devkit checkout predates resource sampling -- pull it",
                    "latest": None,
                    "windows": {},
                }
            )
    rows.sort(key=lambda row: (-host_resources.RANK.get(row["state"], 0), row["host"]))
    return {"hosts": rows, "windows_hours": list(host_resources.WINDOWS_HOURS)}


def login_status(row: Mapping[str, Any]) -> str:
    """A login in words. Signed out only when the CLI said so (red): a login nobody could
    read is not known. "" for a PC that has not said."""
    if row.get("logged_in"):
        return "signed in"
    if not row.get("checked"):
        return ""
    return "signed out" if row.get("state") == FAIL else "not known"


def merge_logins(parts: Parts) -> Any:
    """Each PC's Claude login, one row per PC, worst first (`claude_login.view`). A PC
    that answered with no such section runs a devkit older than the tab; one that never
    answered comes as its error, or as `PENDING` (`merge_machines`)."""
    if not parts:
        return dict(PENDING)
    rows = []
    for host, part in parts:
        if isinstance(part, dict) and "state" in part:
            rows.append({**part, "host": host})
        elif isinstance(part, dict) and "pending" in part:
            rows.append({"host": host, "state": "idle", "detail": "reading…"})
        else:
            said = part.get("error") if isinstance(part, dict) else None
            rows.append(
                {
                    "host": host,
                    "state": "idle",
                    "detail": said
                    or "its devkit checkout predates the Claude logins tab -- pull it",
                }
            )
    rows.sort(key=lambda row: (-RANK.get(row["state"], -1), row["host"]))
    return {"hosts": [{**row, "status": login_status(row)} for row in rows]}


MERGERS: dict[str, Callable[[Parts], Any]] = {
    "passes": merge_passes,
    "fixers": merge_fixers,
    "jobs": merge_jobs,
    "qa": merge_qa,
    "notices": merge_notices,
    "assignment": merge_assignment,
    "resources": merge_resources,
    "logins": merge_logins,
}


def collectors_view(
    declared: list[collectors_config.Collector],
    notes: list[str],
    assignment: object,
    machines: object,
) -> dict:
    """Every declared collector and the PCs told to run it, for the page's "runs on"
    choice (`dashboard_controls`). `hosts` are the PCs it may choose, but for a row whose
    `only_on` names the one PC that can run it; `blind` are the
    ones that answered but did not say what they run, so no choice is made while they
    may already run one."""
    told = assignment if isinstance(assignment, dict) else {}
    hosts = dashboard_controls.answering(machines)
    rows = [
        {
            "project": collector.project,
            "handoff": bool(collector.handoff),
            "scheduled": collector.scheduled,
            "only_on": collector.host,
            "runs_on": sorted(
                host
                for host, modes in told.items()
                if modes.get(collector.project) == collectors_config.RUN
            ),
            "stopped_on": sorted(
                host
                for host, modes in told.items()
                if modes.get(collector.project) == collectors_config.STOP
            ),
        }
        for collector in declared
    ]
    return {
        "collectors": rows,
        "hosts": hosts,
        "blind": [host for host in hosts if host not in told],
        "notes": list(notes),
    }


def _collectors(root: Path, assignment: object, machines: object) -> dict:
    declared, notes = collectors_config.declared(collectors_config.home(root))
    return collectors_view(declared, notes, assignment, machines)


def machine_level(snap: dict) -> str:
    """One PC's colour from its own sections: its jobs, its pass if it runs one, a
    person's step it awaits, a QA report."""
    return overall(_own(snap))


def _own(snap: dict) -> dict:
    # A PC that runs no pass says nothing about the fixers, and may still await a person.
    passes = snap.get("passes")
    if isinstance(passes, dict) and not passes.get("last"):
        passes = {"state": OK, "person": passes.get("person") or []}
    return {**snap, "passes": passes if isinstance(passes, dict) else {}}


def machine_row(host: str, here: bool, snap: dict | None, said: Mapping[str, Any]) -> dict:
    """One PC in the fleet strip. Off on Tailscale is grey, not amber: a PC asleep at night
    is not something wrong."""
    error = str(said.get("error") or "")
    reasons: list[str] = []
    if said.get("offline"):
        level = "idle"
    elif snap is None:
        # Not answered yet is grey; never answered, with a reason, is amber.
        level = WARN if error else "idle"
    else:
        level = machine_level(snap)
        reasons = why(_own(snap))
        # An answer kept from before the PC stopped answering: amber, never green.
        level = WARN if error and level == OK else level
    return {
        "host": host,
        "here": here,
        "state": level,
        "why": ([error] if error else []) + reasons,
        "generated": str((snap or {}).get("generated", "")),
        "error": error,
        "offline": bool(said.get("offline")),
        "pending": snap is None and not error and not said.get("offline"),
    }


def merge_machines(
    mine: dict, others: Mapping[str, Mapping[str, Any]], owed: Parts | None = None
) -> dict:
    """This PC's sections and every other PC's last answer, as one page's sections. `owed`
    is what the PCs with no answer await a person for (`silent_steps`)."""
    here = str(mine.get("host", ""))
    peers = sorted(others.items())
    parts = [(here, mine)] + [
        (host, said["snapshot"]) for host, said in peers if isinstance(said.get("snapshot"), dict)
    ]
    merged: dict[str, Any] = {
        name: MERGERS[name]([(host, snap.get(name)) for host, snap in parts])
        for name in MACHINE_SECTIONS
    }
    if owed and "person" in merged["passes"]:
        answered = _readable([(host, snap.get("passes")) for host, snap in parts], "state")
        merged["passes"]["person"] = merged_person_steps(answered + owed)
    # A PC that never answered still has a logins row, saying why: a PC that is off is
    # where a lapsed login goes unseen.
    silent = [
        (host, {"error": said["error"]} if said.get("error") else PENDING)
        for host, said in peers
        if not isinstance(said.get("snapshot"), dict)
    ]
    merged["logins"] = merge_logins([(host, snap.get("logins")) for host, snap in parts] + silent)
    merged["machines"] = [machine_row(here, True, mine, {})] + [
        machine_row(host, False, said.get("snapshot"), said) for host, said in peers
    ]
    return merged


class Fleet:
    """Every other PC's `--machine` answer, asked over ssh on a thread of its own.

    A request never waits on it, and neither does this PC's own read: `get` hands over
    what the last round brought. A PC that stops answering keeps its last answer, marked
    with why; one Tailscale shows offline is listed as such and asked nothing."""

    def __init__(
        self,
        root: Path = REPO_ROOT,
        run: fleet.Runner | None = None,
        every: float = PEER_SECONDS,
    ):
        self.root = root
        self.run = run or fleet.spawn
        self.every = every
        self.here = fleet.handoff.this_host()
        self.lock = threading.Lock()
        self.found: dict[str, dict] = {}
        # Told of each answer of a PC's first round, so the page need not wait out its own
        # `CACHE_SECONDS` to draw it.
        self.heard: Callable[[], None] = lambda: None

    def read_peer(self, host: str, facts: fleet.fleet_ssh.Known) -> None:
        """Ask one PC. One that has not answered since the page opened is asked first for
        what it can say at once: on 2026-12-27 a busy PC's scheduler query held its login
        off a page for over a minute."""
        with self.lock:
            first = "snapshot" not in self.found.get(host, {})
        if first:
            quick = self.ask(host, facts, "--quick")
            # A checkout too old for the flag refuses it, and the full answer follows.
            if "snapshot" in quick:
                self.record(host, quick)
                self.heard()
        self.record(host, self.ask(host, facts))
        if first:
            self.heard()

    def ask(self, host: str, facts: fleet.fleet_ssh.Known, *flags: str) -> dict:
        """One PC's answer: `{"snapshot": ...}` or `{"error": why}`."""
        argv = fleet.remote_for(
            host, self.root, "devkit_dashboard.py", "--machine", *flags, facts=facts
        )
        code, out = self.run(argv, PEER_TIMEOUT)
        if code != 0:
            if "--machine" in out or "can't open file" in out:
                return {"error": "its devkit checkout predates the fleet page -- pull devkit there"}
            said = (
                fleet.fleet_ssh.diagnose(out, host, facts)
                or f"ssh exited {code}: {out.strip()[-200:]}"
            )
            return {"error": said}
        try:
            snap = json.loads(out)
        except ValueError as exc:
            return {"error": f"answered oddly: {exc}"[:200]}
        return {"snapshot": snap} if isinstance(snap, dict) else {"error": "answered oddly"}

    def record(self, host: str, said: dict) -> None:
        with self.lock:
            kept = self.found.get(host, {}).get("snapshot")
            if "snapshot" not in said and kept is not None:
                said = {**said, "snapshot": kept}
            self.found[host] = said

    def read_once(self) -> None:
        facts = fleet.known_here(self.root)
        online, offline, _said = fleet.workstations(self.root, self.run, facts)
        for host in offline:
            if host != self.here:
                self.record(host, {"offline": True, "error": fleet.OFFLINE})
        asked = [host for host in online if host != self.here]
        with self.lock:
            for host in asked:
                self.found.setdefault(host, {})
        threads = [
            threading.Thread(target=self.read_peer, args=(host, facts), daemon=True)
            for host in asked
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    def start(self) -> threading.Thread:
        def work() -> None:
            while True:
                reader = threading.Thread(target=self.read_once, daemon=True)
                reader.start()
                reader.join()
                time.sleep(self.every)

        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        return thread

    def get(self) -> dict[str, dict]:
        with self.lock:
            return {host: dict(said) for host, said in self.found.items()}


def _jobs(root: Path, failures: dict[str, list[dict]], now: _dt.datetime) -> list[dict]:
    tasks = collectors.scheduled_tasks(root)
    jobs = schedule_health.query(also=frozenset(tasks))
    deliberate = schedule_health.stood_down()
    lines = schedule_health.problems(
        jobs,
        None,
        deliberate,
        artifacts={**schedule_health.ARTIFACTS, **tasks},
        awake=schedule_health.awake_local(),
    )
    machine = Machine(jobs, lines, deliberate, tasks, collectors.status_rows(root))
    return jobs_view(machine, read_jsonl(root / JOB_RUNS), failures, now)


Verdict = tuple[str, str]


def overall(state: dict) -> str:
    """The page's colour: the worst job, the fixers, red for a person's step, and
    attention for a robo QA report or a change flagged in the trail."""
    return max([OK, *(level for level, _ in judged(state))], key=lambda level: RANK[level])


def why(state: dict) -> list[str]:
    """What makes `overall` what it is, worst first, each said once: what a coloured
    pill says on hover. A colour with no reason beside it left the person guessing."""
    said: dict[str, str] = {}
    for level, reason in judged(state):
        if level != OK and RANK[level] > RANK.get(said.get(reason, ""), -1):
            said[reason] = level
    return sorted(said, key=lambda reason: -RANK[said[reason]])


def judged(state: dict) -> list[Verdict]:
    """Every `(level, reason)` the state's colour is the worst of: `overall` and `why`
    read this one list, so a pill's colour and its reason cannot drift apart."""
    verdicts = [*_job_levels(state), *_pass_levels(state), *_machine_levels(state)]
    qa = state.get("qa")
    if isinstance(qa, dict) and qa.get("reports"):
        verdicts.append((WARN, f"robo QA: {len(qa['reports'])} report(s) to read"))
    notes = state.get("notices")
    if isinstance(notes, dict) and notes.get("attention"):
        verdicts.append((WARN, f"{notes['attention']} notice(s) need you on the Notices tab"))
    changes = state.get("changes")
    if isinstance(changes, dict) and changes.get("attention"):
        verdicts.append((WARN, f"{changes['attention']} change(s) need a look on the Changes tab"))
    return verdicts


def _job_levels(state: dict) -> list[Verdict]:
    jobs = state.get("jobs")
    return [_job_verdict(job) for job in jobs] if isinstance(jobs, list) else []


def _job_verdict(job: dict) -> Verdict:
    name = str(job.get("name", "a job")) + (f" on {job['host']}" if job.get("host") else "")
    return job["state"], f"job {name}: {job['detail']}" if job.get("detail") else f"job {name}"


def _pass_levels(state: dict) -> list[Verdict]:
    passes = state.get("passes")
    if not isinstance(passes, dict) or "state" not in passes:
        return []
    verdicts = [(passes["state"], f"fixers: {passes.get('verdict', '')}")]
    for step in passes.get("person") or []:
        said = step.get("step", "") if isinstance(step, dict) else str(step)
        verdicts.append((FAIL, f"your step: {said}"))
    return verdicts


def _machine_levels(state: dict) -> list[Verdict]:
    # One PC's own (`machine_level`); the page's merged section is coloured through
    # `machines` instead, so a full disk counts once.
    verdicts = []
    resources = state.get("resources")
    if isinstance(resources, dict) and resources.get("state") in RANK:
        detail = resources.get("detail") or resources["state"]
        verdicts.append((resources["state"], f"resources: {detail}"))
    machines = state.get("machines")
    for m in machines if isinstance(machines, list) else []:
        if isinstance(m, dict) and m.get("state") in RANK:
            # A PC's own reasons, unprefixed, so the merged step it shares reads once.
            reasons = m.get("why") or [f"{m.get('host')}: {m.get('error') or m['state']}"]
            verdicts += [(m["state"], reason) for reason in reasons]
    return verdicts


# The sections that can take seconds: the scheduler query, a first read of every new
# fixer transcript, every project's change trail, and starting the Claude CLI for its
# login. `State.prime` reads the rest
# before the server listens, and the worker's full read brings these.
SLOW = frozenset({"fixers", "jobs", "changes", "logins"})
# What a PC's first answer skips, a peer's (`Fleet.read_peer`) and this one's own
# (`State.early`). The login stays: it is two seconds on a PC whose scheduler query takes
# half a minute.
EARLY_SLOW = SLOW - {"logins"}
PENDING = {"pending": True}


def machine_snapshot(
    root: Path = REPO_ROOT,
    now: _dt.datetime | None = None,
    skip: frozenset[str] = frozenset(),
    items: list[harness_triage.Item] | None = None,
) -> dict:
    """This PC's own sections (`MACHINE_SECTIONS`): what `--machine` prints for the PC
    that serves the page, which asks every other one over ssh (`Fleet`)."""
    now = now or _dt.datetime.now(_dt.timezone.utc)
    if items is None:
        loaded = _section(lambda: harness_triage.load(root))
        items = loaded if isinstance(loaded, list) else []
    resolutions = [_ledger_row(i) for i in items if i.event == harness_triage.RESOLVED_EVENT]
    failures = job_failures(items)

    def section(name: str, build: Callable[[], Any]) -> Any:
        return dict(PENDING) if name in skip else _section(build)

    return {
        "host": fleet.handoff.this_host(),
        "generated": _iso(now),
        "partial": bool(skip),
        "passes": _section(
            lambda: passes_view(
                read_jsonl(root / FIX_HISTORY),
                now,
                person=person_steps(items, harness_triage.harness_events.host_name()),
            )
        ),
        "fixers": section(
            "fixers",
            lambda: sessions_view(
                fixer_sessions(CLAUDE_PROJECTS, root / SESSION_CACHE, now), resolutions, now
            ),
        ),
        "jobs": section("jobs", lambda: _jobs(root, failures, now)),
        "qa": _section(lambda: qa_state.view(root)),
        "notices": _section(lambda: notices.view(root, now)),
        "assignment": _section(
            lambda: collectors_config.load_assignment(
                collectors_config.home(root) / collectors_config.ASSIGNMENT
            )
        ),
        "resources": _section(lambda: host_resources.view(root, now)),
        "logins": section("logins", lambda: claude_login.view(now)),
    }


def snapshot(
    root: Path = REPO_ROOT,
    now: _dt.datetime | None = None,
    skip: frozenset[str] = frozenset(),
    peers: Callable[[], Mapping[str, Mapping[str, Any]]] | None = None,
) -> dict:
    """Everything the page draws, read fresh; each section named in `skip` is `PENDING`
    and the state is `partial`. `peers` hands over every other PC's last answer
    (`Fleet.get`), merged into each of `MACHINE_SECTIONS`; without it, this PC alone."""
    now = now or _dt.datetime.now(_dt.timezone.utc)
    items = _section(lambda: harness_triage.load(root))
    items = items if isinstance(items, list) else []
    mine = machine_snapshot(root, now, skip, items)
    others = peers() if peers else {}
    fleet_rows = fleet_items(root, items)
    merged = merge_machines(mine, others, silent_steps(fleet_rows, others))
    trails = {host: (said.get("snapshot") or {}).get("trail") for host, said in others.items()}
    state = {
        "generated": _iso(now),
        "host": socket.gethostname(),
        "partial": bool(skip),
        **merged,
        "collectors": _section(
            lambda: _collectors(root, merged.get("assignment"), merged.get("machines"))
        ),
        "ledger": _section(lambda: ledger_view(fleet_rows, now)),
        "dashboards": _section(lambda: _dashboards(root)),
        # Each PC's trail holds only the results that PC produced, so every PC's is joined.
        "changes": (
            dict(PENDING)
            if "changes" in skip
            else _section(lambda: change_fleet.view(root, now, trails))
        ),
    }
    state["overall"] = overall(state)
    state["why"] = why(state)
    return state


def quick_snapshot() -> dict:
    """`snapshot` without its `SLOW` sections: what the page draws while they are read."""
    return snapshot(skip=SLOW)


# --- serving --------------------------------------------------------------------------


class State:
    """What a worker thread last read; a request only ever hands that over.

    A dashboard reads, it does not compute (`.claude/rules/dashboards.md`): a full
    `snapshot` takes seconds -- the scheduler query, every new fixer transcript -- and a
    request that waited on one was a page that loaded for as long. So `prime` takes the
    cheap `quick` read before the server listens, `start` runs the full read every `ttl`
    seconds on a thread of its own, and `get` returns the latest without reading anything.
    `refresh` asks the worker for a read now and does not wait for it.

    The first full read is as slow as its slowest section, over a minute on a PC a deploy
    is keeping busy, so until it lands `early`, where there is one, is read beside it: at
    once, and again at each `refresh`.
    """

    def __init__(
        self,
        read: Callable[[], dict] = snapshot,
        ttl: float = CACHE_SECONDS,
        quick: Callable[[], dict] | None = None,
        early: Callable[[], dict] | None = None,
    ):
        self.read, self.ttl = read, ttl
        self.quick, self.early = quick or read, early
        self.value: dict = {"partial": True}
        self.failed = ""
        self.wanted = threading.Event()
        # Whether a full read has landed, which no early one may then replace.
        self.full = False
        self.lock = threading.Lock()
        self.news = threading.Event()

    def prime(self) -> None:
        """The quick read, so the first request has the page's cheap sections to draw."""
        self.value = self.quick()

    def start(self) -> threading.Thread:
        thread = threading.Thread(target=self._work, daemon=True)
        thread.start()
        if self.early:
            threading.Thread(target=self._work_early, daemon=True).start()
        return thread

    def _work_early(self) -> None:
        while not self.full:
            self.news.clear()
            self.read_early()
            self.news.wait(self.ttl)

    def read_early(self) -> None:
        """One `early` read into `value`, dropped once a full read has landed."""
        value = self.early() if self.early else {}
        with self.lock:
            if value and not self.full:
                self.value = value

    def _work(self) -> None:
        # Each read on a thread of its own: one that raises ends that thread, which
        # `threading.excepthook` reports with its traceback, and never this loop.
        while True:
            reader = threading.Thread(target=self.read_once, daemon=True)
            reader.start()
            reader.join()
            self.wanted.wait(self.ttl)
            self.wanted.clear()

    def read_once(self) -> None:
        """One full read into `value`. A read that raises keeps the last value, says why
        in `failed` for the page, and re-raises for the traceback."""
        try:
            value = self.read()
            with self.lock:
                self.value, self.full = value, True
            self.failed = ""
        # Any exception, not `SECTION_ERRORS`: those a section already catches, and what
        # reaches here is a bug that must show on the page as well as in the log.
        except Exception as exc:
            self.failed = f"{type(exc).__name__}: {exc}"
            raise

    def refresh(self) -> None:
        self.wanted.set()
        self.news.set()

    def get(self) -> dict:
        value = self.value
        return {**value, "worker_error": self.failed} if self.failed else value


def served_state(peers: Fleet, root: Path = REPO_ROOT) -> State:
    """The served page's `State`, told of each answer of `peers`' first round."""
    state = State(
        read=lambda: snapshot(root, peers=peers.get),
        quick=lambda: snapshot(root, skip=SLOW, peers=peers.get),
        early=lambda: snapshot(root, skip=EARLY_SLOW, peers=peers.get),
    )
    peers.heard = state.refresh
    return state


CONTROLS_OFF = "this dashboard was started without its controls"
# The largest control request read: one is a few short strings.
CONTROL_BODY_LIMIT = 4096
# The most of a longer one read only to be thrown away, so its refusal still arrives.
CONTROL_DRAIN_LIMIT = 1024 * 1024


def control_body(length_said: str, stream: BufferedIOBase) -> bytes | None:
    """A control request's body off `stream`; None when its length is no number or is
    over `CONTROL_BODY_LIMIT`.

    Read before any answer, a refusal included: a socket closed with a body still unread
    is reset, and Windows then drops the answer the client had not read yet."""
    try:
        length = int(length_said)
    except ValueError:
        return None
    if length < 0:
        return None
    body = stream.read(min(length, CONTROL_DRAIN_LIMIT))
    return body if length <= CONTROL_BODY_LIMIT else None


def handler(
    state: State, page: Path = PAGE, controls: dashboard_controls.Controls | None = None
) -> type[BaseHTTPRequestHandler]:
    """The routes: the page, `/api/state` with every control's progress beside the
    worker's read, and `POST dashboard_controls.CONTROL_PATH`, which starts a control and
    returns (`dashboard_controls`)."""
    token = controls.token if controls else ""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # the name http.server dispatches on
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                body = dashboard_controls.page_with_token(
                    page.read_bytes(), self.headers.get("host", ""), token
                )
                self._send(200, "text/html; charset=utf-8", body)
            elif path == "/api/state":
                if "fresh=1" in self.path:
                    state.refresh()
                current = {**state.get(), "controls": controls.view() if controls else []}
                self._send(200, "application/json", json.dumps(current).encode("utf-8"))
            elif path == "/healthz":
                self._send(200, "text/plain", b"ok")
            else:
                self._send(404, "text/plain", b"not found")

        def do_POST(self) -> None:  # the name http.server dispatches on
            body = control_body(self.headers.get("content-length", "0"), self.rfile)
            if self.path.split("?", 1)[0] != dashboard_controls.CONTROL_PATH:
                self._json(404, {"error": "not found"})
                return
            if controls is None:
                self._json(503, {"error": CONTROLS_OFF})
                return
            headers = {name.lower(): value for name, value in self.headers.items()}
            if why := dashboard_controls.refused(headers, token):
                self._json(403, {"error": why})
                return
            if body is None:
                self._json(400, {"error": "the request body is missing or too long"})
                return
            ask = dashboard_controls.parse(body)
            if isinstance(ask, str):
                self._json(400, {"error": ask})
                return
            self._json(*controls.start(ask))

        def _json(self, code: int, payload: object) -> None:
            self._send(code, "application/json", json.dumps(payload).encode("utf-8"))

        def _send(self, code: int, kind: str, body: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: object) -> None:
            return  # the gateway keeps the dashboard's output; a line per poll is noise

    return Handler


def watch_parent(interval: float = 5.0) -> None:
    """End this process once the gateway that started it is gone. On Windows its job
    object does that; elsewhere an orphan is re-parented, which is what this watches."""
    if os.name == "nt":
        return
    parent = os.getppid()

    def watch() -> None:
        while os.getppid() == parent:
            time.sleep(interval)
        os._exit(0)

    threading.Thread(target=watch, daemon=True).start()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=0, help="serve on 127.0.0.1:PORT")
    parser.add_argument("--once", action="store_true", help="print the state as JSON and exit")
    parser.add_argument(
        "--machine", action="store_true", help="print this PC's own sections as JSON and exit"
    )
    parser.add_argument(
        "--quick", action="store_true", help="with --machine, leave out the slow sections"
    )
    args = parser.parse_args(argv)
    if args.machine and args.quick:
        print(json.dumps(machine_snapshot(skip=EARLY_SLOW)))
        return 0
    if args.machine:
        # The trail goes to the serving PC alone, never into the page's own state: packed,
        # it means nothing there.
        print(json.dumps({**machine_snapshot(), "trail": change_fleet.packed()}))
        return 0
    if args.once or not args.port:
        print(json.dumps(snapshot(), indent=2))
        return 0
    watch_parent()
    peers = Fleet()
    state = served_state(peers)
    peers.start()
    state.prime()

    def ended() -> None:
        # What a control changed on a PC is read there: ask the PCs again, then read.
        peers.read_once()
        state.refresh()

    controls = dashboard_controls.Controls(
        lambda: dashboard_controls.known_from(state.get()), ended=ended
    )
    server = ThreadingHTTPServer((HOST, args.port), handler(state, controls=controls))
    state.start()
    print(f"devkit dashboard on http://{HOST}:{args.port}/", flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    utf8_console.pin()
    sys.exit(main())
