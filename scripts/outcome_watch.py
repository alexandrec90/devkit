#!/usr/bin/env python3
"""Whether broken apps are getting fixed, judged by what happened and not by what was logged.

    outcome_watch.py report    # this PC's last report, as JSON: what a peer reads over SSH
    outcome_watch.py look      # look now, and tell the owner what is wrong

From 2026-12-27 to 12-29 no app was being fixed and nothing said so. One PC sends fixers
(`devkit.fixPass`), its Claude login had been cut off, and every pass there reported that
another PC would take the work. Each job was doing its part; the outcome was nobody's.

So every PC's after-merge pass looks, every `EVERY`, in two halves:

- **Its own report** (`report_here`), kept in `logs/outcome-watch/`: whether it sends
  fixers, whether Claude is signed in, when the fix pass last ran, how many automated
  sessions really started here in a day, and what is broken here since when.
- **Every PC's, judged together** (`judge`), so a PC that is off, or whose jobs died, is
  noticed by another.

What is told, each once it has stood for two looks (`CONFIRM`) and then once a day:

| kind | told when |
| --- | --- |
| `cannot-send` | no PC that answered can start a fixer: signed out, its pass stopped, or off |
| `over-limit` | more than `session_budget.DAILY` sessions started across the PCs in a day |
| `uncounted` | a PC started more sessions than its budget log has, so the limit was passed by |
| `nobody-sent` | something has been broken for `BROKEN_FOR` and no session was sent at it |

**Sessions are counted from Claude Code's own transcripts**, by the sentence each automated
session opens with, and only where Claude answered: a login that is gone starts a session
that never does anything. The budget's log is what is being checked, so it is not the source.

**An alert is a dashboard notice, and one push** (`PUSHED`), the one exception to the owner's
decision of 2026-12-19 that devkit pushes nothing: they asked for this one on 2026-12-29, since
a red dashboard had gone unread for two days. A push goes through a public server, so it
names no PC, project or account, and one PC sends it (`job_claims.ALERT`).

A PC that cannot be judged is no alarm, and it hides none: with no PC that sends fixers heard
from, one with no report yet may be it, and a PC that reaches no other cannot tell the others
are off from itself being offline. A sending PC that says it cannot is told whatever the rest
say: held back for them, it told nobody for 16 hours on 2026-12-30.

Tested in `tests/test_outcome_watch.py`, and in a simulated week of the real dispatch code in
`tests/test_simulated_week.py`.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import itertools
import json
import sys
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import claude_login
import collector_handoff as handoff
import devkit_notify
import devkit_project
import e2e_results
import fix_checks
import fix_ledger
import fix_red
import fix_stall
import fixer_token
import fleet
import job_claims
import machine_role
import notices
import projects_root
import session_budget
import session_transcripts
import sweep
import utf8_console

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = "outcome_watch.py"
REPORT = Path("logs") / "outcome-watch" / "report.json"
STATE = Path("logs") / "outcome-watch" / "state.json"
HISTORY = Path("logs") / "fix-pass.history.jsonl"

EVERY = _dt.timedelta(minutes=20)
# How long a problem must have stood before it is told: a second look, so a PC restarting
# for an update is not an outage. With `EVERY` it keeps a signed-out PC under the hour.
CONFIRM = _dt.timedelta(minutes=15)
TELL_AGAIN = _dt.timedelta(days=1)
BROKEN_FOR = _dt.timedelta(hours=24)
DAY = session_budget.DAY
# The pass fires every half hour and may take most of one.
PASS_STOPPED = _dt.timedelta(minutes=90)
# A report not rewritten for this long is of a PC whose scheduled jobs are not running.
REPORT_STOPPED = _dt.timedelta(minutes=90)
SSH_TIMEOUT = 60
# The budget's log is written as a session opens and the transcript just after, so the log
# is read a little further back than the transcripts.
LOG_SLACK = _dt.timedelta(minutes=10)

# How every session devkit starts opens (`fix_prompts.ROLE`, which an after-merge task's has
# too, and `robo_qa.brief`); a test holds each to the prompt that is sent.
OPENINGS = (
    "You are a fixer session, dispatched by the fix pass.",
    "You are a robo QA session, dispatched by devkit.",
)
# What Claude Code writes as the model of a reply it made up itself, "Login expired" say.
NO_REPLY = "<synthetic>"
# A transcript's first prompt comes within its first few records.
HEAD_RECORDS = 60

CANNOT_SEND = "cannot-send"
OVER_LIMIT = "over-limit"
UNCOUNTED = "uncounted"
NOBODY_SENT = "nobody-sent"

PUSH_TITLE = "devkit needs you"
PUSHED = {
    CANNOT_SEND: "Broken apps are not being fixed: no PC can start Claude. The devkit "
    "dashboard's notices say what to do.",
    OVER_LIMIT: "More automated Claude sessions ran today than the daily limit allows. "
    "Details are in the devkit dashboard's notices.",
    UNCOUNTED: "Automated Claude sessions ran without being counted towards the daily limit. "
    "Details are in the devkit dashboard's notices.",
    NOBODY_SENT: "Something has been broken for a day and nothing was sent to fix it. "
    "Details are in the devkit dashboard's notices.",
}


@dataclass(frozen=True)
class Problem:
    kind: str
    title: str
    message: str


# --- this PC's report ----------------------------------------------------------------------------


def _now() -> _dt.datetime:
    return _dt.datetime.now(_dt.UTC)


def _when(stamp: object) -> _dt.datetime | None:
    try:
        when = _dt.datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=_dt.UTC)


def _older(stamp: object, now: _dt.datetime, than: _dt.timedelta) -> bool:
    """Whether `stamp` is at least `than` ago; one that cannot be read is."""
    when = _when(stamp)
    return when is None or now - when >= than


def _read(path: Path) -> dict:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(".part")
    part.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    part.replace(path)


def _records(lines: Iterable[str]) -> Iterator[dict]:
    """Each line's record; an empty one for a line that holds none, so a count still counts it."""
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            row = None
        yield row if isinstance(row, dict) else {}


def _opened(records: Iterator[dict]) -> str:
    """When the session whose first prompt is next in `records` started, if devkit opened it."""
    for n, row in enumerate(itertools.islice(records, HEAD_RECORDS)):
        said = [e for e in session_transcripts.claude_events(row, n) if e.kind == "user"]
        if said:
            ours = said[0].text.lstrip().startswith(OPENINGS)
            return str(row.get("timestamp") or "") if ours else ""
    return ""


def _answered(row: dict) -> bool:
    message = row.get("message") if row.get("type") == "assistant" else None
    return isinstance(message, dict) and message.get("model") != NO_REPLY


def session_start(path: Path) -> str:
    """When the automated session in transcript `path` started, or "" when it is not one or
    Claude never answered it."""
    try:
        with path.open(encoding="utf-8", errors="replace") as lines:
            records = _records(lines)
            started = _opened(records)
            return started if started and any(map(_answered, records)) else ""
    except OSError:
        return ""


def sessions_since(since: _dt.datetime, claude_root: Path | None = None) -> int:
    """How many automated sessions Claude answered on this PC started at or after `since`."""
    root = claude_root or session_transcripts.CLAUDE_ROOT
    started = set()
    for path in root.glob("*/*.jsonl"):
        try:
            if path.stat().st_mtime < since.timestamp():
                continue
        except OSError:
            continue
        stamp = session_start(path)
        when = _when(stamp) if stamp else None
        if when is not None and when >= since:
            started.add(stamp)  # one session resumed elsewhere is copied, stamp and all
    return len(started)


def broken_here(
    root: Path, projects: Sequence[str], dispatches: bool, history: list[dict]
) -> dict[str, dict]:
    """What is broken on this PC now: `{name: {project, claim}}`. `claim` is a reported
    check's, whose fixer is the devkit session its ledger row is sent.

    A tier's result on a PC it is no longer assigned to is never replaced, so it is read only
    where it is (`fix_red.e2e_here`). A branch's own gate is GitHub's, and only the PC that
    sends fixers reads it, into its history."""
    found: dict[str, dict] = {}
    mine = fix_red.e2e_here(list(projects), root=root)
    tiers = [(e2e_results.E2E, mine), (e2e_results.HEALTH, mine)]
    if dispatches:
        tiers.append((e2e_results.MEDIUM, list(projects)))
    for tier, names in tiers:
        for project in names:
            result = e2e_results.read(project, root, tier)
            if result is not None and result.status == e2e_results.FAILED:
                found[f"{project}: {tier.workflow}"] = {"project": project, "claim": ""}
    for one in fix_checks.stuck(root, projects_root.projects_root(root)):
        claim = fix_checks.claim_of(one.project, one.ident)
        found[f"{one.project}: check {one.ident}"] = {"project": one.project, "claim": claim}
    waiting = history[-1].get("waiting") if dispatches and history else None
    for names in waiting if isinstance(waiting, dict) else ():
        for name in names.split(", "):
            project, _, what = name.partition(" ")
            if what.startswith("origin/") and "(" not in what:
                found[f"{project}: its tests on GitHub"] = {"project": project, "claim": ""}
    return found


def last_pass(root: Path) -> str:
    """When this PC's fix pass last finished, switched off or not; "" when it never did."""
    try:
        lines = (root / HISTORY).read_text(encoding="utf-8").splitlines()
        return str(json.loads(lines[-1])["when"]) if lines else ""
    except (OSError, ValueError, KeyError, TypeError):
        return ""


def sent_here(root: Path, now: _dt.datetime) -> list[dict]:
    """Each live session this PC sent in the last fortnight, and what at."""
    boxes = projects_root.projects_root(root) / projects_root.BOXES_DIR_NAME
    ledger = fix_ledger.read_ledger(boxes / fix_ledger.LEDGER_NAME)
    return [
        {
            "when": when.isoformat(timespec="seconds"),
            "projects": sorted(fix_ledger.projects_of(key, entry)),
            "claims": [str(claim) for claim in entry.get("claims") or ()],
        }
        for when, key, entry in fix_ledger.live_sends(ledger)
        if now - when <= _dt.timedelta(days=14)
    ]


def report_here(
    root: Path,
    now: _dt.datetime,
    *,
    host: str = "",
    login: Callable[[], dict] = claude_login.read_status,
    claude_root: Path | None = None,
    projects: Sequence[str] | None = None,
) -> dict:
    """This PC's report. Something broken keeps the time it was first seen broken, from the
    last report, so a report never made before starts every clock now."""
    dispatches = machine_role.dispatches_beside(root)
    earlier = _read(root / REPORT).get("broken")
    earlier = earlier if isinstance(earlier, dict) else {}
    names = devkit_project.known_projects() if projects is None else projects
    history = fix_stall.read_history(root / HISTORY)
    stamp = now.isoformat(timespec="seconds")
    broken = broken_here(root, names, dispatches, history)
    for name, row in broken.items():
        before = earlier.get(name)
        row["since"] = str(before.get("since") or stamp) if isinstance(before, dict) else stamp
    state, why = claude_login.judge(login(), now)
    return {
        "host": host or handoff.this_host(),
        "when": stamp,
        "dispatches": dispatches,
        # A fixer token starts fixers with nobody signed in.
        "signed_out": why if state == claude_login.FAIL and not fixer_token.usable(now) else "",
        "last_pass": last_pass(root),
        "sessions": sessions_since(now - DAY, claude_root),
        "counted": len(session_budget.sent(root, now - LOG_SLACK)),
        "broken": broken,
        "sent": sent_here(root, now),
    }


# --- every PC's, judged --------------------------------------------------------------------------


@dataclass(frozen=True)
class Fleet:
    """What this PC could learn: each PC's report, those that did not answer, and those that
    answered with none, which nothing may be concluded from."""

    reports: tuple[dict, ...] = ()
    silent: tuple[str, ...] = ()
    unknown: tuple[str, ...] = ()
    alone: bool = False


def cannot(report: dict, now: _dt.datetime) -> str:
    """Why the PC `report` is from starts no fixer now, or ""."""
    if _older(report.get("when"), now, REPORT_STOPPED):
        return "its scheduled jobs have stopped"
    if report.get("signed_out"):
        return f"Claude is {report['signed_out']}"
    if _older(report.get("last_pass"), now, PASS_STOPPED):
        return "its fix pass (devkit-fix-pass) has stopped"
    return ""


def _sending(fleet_: Fleet, now: _dt.datetime) -> Problem | None:
    dispatching = [r for r in fleet_.reports if r.get("dispatches")]
    if not dispatching and (fleet_.alone or fleet_.unknown):
        return None  # the one that sends may be one of those not heard from
    reasons = {str(r.get("host")): cannot(r, now) for r in dispatching}
    if any(not why for why in reasons.values()):
        return None
    lines = [f"{host}: {why}." for host, why in sorted(reasons.items())]
    if fleet_.unknown:
        lines.append(f"No report yet from: {', '.join(sorted(fleet_.unknown))}.")
    if not dispatching:
        lines.append('No PC that answered has devkit.fixPass set to "dispatch".')
        if fleet_.silent:
            lines.append(f"Off or unreachable: {', '.join(sorted(fleet_.silent))}.")
    title = "Broken apps are not being fixed: no PC can start Claude"
    return Problem(CANNOT_SEND, title, "\n".join(lines))


def _count(report: dict, name: str) -> int:
    value = report.get(name)
    return value if isinstance(value, int) else 0


def _sessions(fleet_: Fleet) -> list[Problem]:
    ran = {str(r.get("host")): _count(r, "sessions") for r in fleet_.reports}
    total, found = sum(ran.values()), []
    if total > session_budget.DAILY:
        where = ", ".join(f"{host} {n}" for host, n in sorted(ran.items()) if n)
        said = f"Counted from the sessions' own transcripts: {where}."
        title = (
            f"{total} automated Claude sessions in 24 hours; the limit is {session_budget.DAILY}"
        )
        found.append(Problem(OVER_LIMIT, title, said))
    lines = [
        f"{r.get('host')}: {_count(r, 'sessions')} ran, {_count(r, 'counted')} counted."
        for r in fleet_.reports
        if _count(r, "sessions") > _count(r, "counted")
    ]
    if lines:
        title = "Automated Claude sessions ran outside the daily limit"
        why = "Something starts sessions without scripts/session_budget.py."
        found.append(Problem(UNCOUNTED, title, "\n".join([*sorted(lines), why])))
    return found


def _attended(row: dict, sent: Iterable[dict]) -> bool:
    """Whether a session was sent at `row` since it broke. A reported check's fixer is the
    devkit session, which its claim names; a project's own is sent at the project."""
    since = _when(row.get("since"))
    for one in sent:
        when = _when(one.get("when"))
        if since is None or when is None or when < since:
            continue
        claim = row.get("claim")
        if claim in (one.get("claims") or ()) if claim else row.get("project") in one["projects"]:
            return True
    return False


def _unattended(fleet_: Fleet, now: _dt.datetime) -> Problem | None:
    sent = [one for r in fleet_.reports for one in r.get("sent") or ()]
    lines = []
    for report in fleet_.reports:
        if _older(report.get("when"), now, REPORT_STOPPED):
            continue  # what was broken then may not be now
        for name, row in sorted((report.get("broken") or {}).items()):
            if _older(row.get("since"), now, BROKEN_FOR) and not _attended(row, sent):
                since = str(row.get("since"))[:16].replace("T", " ")
                lines.append(f"{name} (on {report.get('host')}, since {since} UTC)")
    if not lines:
        return None
    title = f"{len(lines)} broken for over a day with nobody sent to fix them"
    return Problem(NOBODY_SENT, title, "\n".join(lines))


def judge(fleet_: Fleet, now: _dt.datetime) -> list[Problem]:
    """What is wrong with the outcome across the PCs `fleet_` has."""
    found = [_sending(fleet_, now), *_sessions(fleet_), _unattended(fleet_, now)]
    return [problem for problem in found if problem is not None]


# --- asking, and telling -------------------------------------------------------------------------


def ask(root: Path, mine: dict, run: fleet.Runner = fleet.spawn) -> Fleet:
    """`mine` and each other workstation's report, over SSH."""
    here = str(mine["host"])
    facts = fleet.known_here(root)
    online, offline, _ = fleet.workstations(root, run, facts)
    reports, silent, unknown = [mine], [host for host in offline if host != here], []
    for host in online:
        if host == here:
            continue
        argv = fleet.remote_for(host, root, SCRIPT, "report", facts=facts)
        code, out = run(argv, SSH_TIMEOUT)
        said = _last_json(out) if code == 0 else None
        if said:
            reports.append({**said, "host": host})
        elif code == 0 or "can't open file" in out:
            unknown.append(host)
        else:
            silent.append(host)
    alone = len(reports) == 1 and not unknown
    return Fleet(tuple(reports), tuple(silent), tuple(unknown), alone)


def _last_json(out: str) -> dict[str, Any] | None:
    lines = out.strip().splitlines()
    try:
        said = json.loads(lines[-1]) if lines else None
    except ValueError:
        return None
    return said if isinstance(said, dict) and said.get("when") else None


@dataclass(frozen=True)
class Seams:
    """What a look reaches outside itself."""

    ask: Callable[[Path, dict], Fleet] = ask
    report: Callable[[Path, _dt.datetime], dict] = report_here
    push: Callable[..., bool] = devkit_notify.notify
    git_for: Callable[[Path], job_claims.Git] = sweep.git_for
    notice: Callable[..., bool] = notices.record
    now: Callable[[], _dt.datetime] = field(default=_now)


def tell(root: Path, problems: list[Problem], state: dict, seams: Seams) -> list[str]:
    """Tell the owner each of `problems` that is confirmed and not told in a day, and that
    one told is over; the lines for the log. `state` keeps both clocks."""
    now, lines = seams.now(), []
    stamp = now.isoformat(timespec="seconds")
    first, told = state.setdefault("first", {}), state.setdefault("told", {})
    current = {problem.kind for problem in problems}
    # The pass's own try at a login that is gone reads as somebody sent until it is read back.
    standing = {NOBODY_SENT} if CANNOT_SEND in current else set()
    for kind in set(first) - current - standing:
        del first[kind]
        if told.pop(kind, None):
            seams.notice("outcome", f"Over: {kind.replace('-', ' ')}", "", root=root, now=now)
            # Given back by the PC that pushed it, or the next outage today is never pushed.
            job_claims.release(seams.git_for(root), f"alert-{kind}", handoff.this_host())
            lines.append(f"outcome: {kind} is over")
    for problem in problems:
        since = first.setdefault(problem.kind, stamp)
        if not _older(since, now, CONFIRM):
            lines.append(f"outcome: {problem.kind} seen, told if it is still so at the next look")
            continue
        if problem.kind in told and not _older(told[problem.kind], now, TELL_AGAIN):
            continue
        told[problem.kind] = stamp
        seams.notice("outcome", problem.title, problem.message, attention=True, root=root, now=now)
        lines.append(f"outcome: {problem.title}")
        # Its cause is already pushed, and a second push at the same minute says nothing.
        if problem.kind == NOBODY_SENT and CANNOT_SEND in current:
            continue
        lines.append(_push(root, problem.kind, seams, now))
    return lines


def _push(root: Path, kind: str, seams: Seams, now: _dt.datetime) -> str:
    """One push for the whole fleet: every PC sees the same problem within the hour."""
    git = seams.git_for(root)
    won = job_claims.claim(
        git, f"alert-{kind}", job_claims.ALERT, handoff.this_host(), now.timestamp()
    )
    if won.outcome == job_claims.LOST:
        return f"outcome: {kind} pushed by {won.holder or 'another PC'}"
    sent = seams.push(PUSH_TITLE, PUSHED[kind], priority="high")
    return f"outcome: {kind} {'pushed' if sent else 'NOT pushed'}"


def look(root: Path = REPO_ROOT, seams: Seams | None = None, *, always: bool = False) -> list[str]:
    """Write this PC's report, judge every PC's, and tell; the lines for the log. Nothing
    when the last look is younger than `EVERY`, bar `always`."""
    seams = seams or Seams()
    now, state = seams.now(), _read(root / STATE)
    if not always and not _older(state.get("looked"), now, EVERY):
        return []
    mine = seams.report(root, now)
    _write(root / REPORT, mine)
    lines = tell(root, judge(seams.ask(root, mine), now), state, seams)
    state["looked"] = now.isoformat(timespec="seconds")
    _write(root / STATE, state)
    return lines or ["outcome: nothing wrong"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("verb", choices=("report", "look"))
    args = parser.parse_args(argv)
    if args.verb == "report":
        print(json.dumps(_read(REPO_ROOT / REPORT)))
        return 0
    for line in look(always=True):
        print(line)
    return 0


if __name__ == "__main__":
    utf8_console.pin()
    sys.exit(main())
