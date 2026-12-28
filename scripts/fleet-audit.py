#!/usr/bin/env python3
"""Once a day, one Opus session audits every PC in the fleet and fixes what it finds.

The tripwires (`fix_tripwires.py`) fire the moment a known shape of trouble appears, and
`fix_stall.py` the moment a known wait lasts too long. Both only see what someone thought
to encode, and the harness has been surprised often enough that this is not enough on its
own: on 2026-12-01 a cancelled run nobody had imagined held ten adoptions all day. This
job is the backstop for the shapes nobody has encoded yet. It looks at everything with no
list of what to look for, once a day, on whichever PC wins the day's claim.

    fleet-audit.py snapshot     # this PC, as JSON: what the auditing PC reads over SSH
    fleet-audit.py run          # the scheduled job: claim the day, gather, send the session
    fleet-audit.py run --plan   # gather and write the bundle, send nothing

**The fleet is whatever is on the tailnet** (`fleet.tailnet_hosts`), as for `fleet.py`:
adding a PC is joining the tailnet, with no list here to edit. Each PC answers
`snapshot` over SSH (`fleet.remote_script`), and one that does not answer is in the
bundle with the reason, which is itself something the auditor looks at.

**One PC a day.** The job runs on every PC, and the first to create
`refs/devkit/claim/audit-<date>` (`job_claims.AUDIT`) audits; the others exit. Only a PC
whose fix pass dispatches (`devkit.fixPass`) may claim it: the auditor's friction and the
branch it ships are read back by that PC's pass and ship job. The date is the scheduled
fire's (`audit_day`), so a fire a PC slept through and caught up late is that day's still.

**What the session does with it is the point.** It is told to fix every defect it finds
in devkit, in its own tree, with a regression test, and ship it -- and to unstick what is
stuck now. What needs something outside the repository goes in `logs/friction.md`, which
the pass files on the ledger and sends the devkit session at. Nothing is reported to a
person. The previous day's audit tree is in the bundle, so an auditor that died or found
nothing is itself audited the next morning.

Tested in `tests/test_fleet_audit.py`.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import shutil
import sys
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_tabs
import bg_sessions
import collector_handoff as handoff
import devkit_project
import fix_cycle
import fix_ledger
import fix_loop
import fix_prompts
import fix_stall
import fix_trigger
import fix_tripwires
import fleet
import harness_triage as triage
import host_memory
import job_claims
import projects_root
import schedule_health
import session_budget
import ship_intent
import sweep
import utf8_console
import worktree

REPO_ROOT = Path(__file__).resolve().parents[1]
LOG = Path("logs") / "fleet-audit.log"
BUNDLE = Path("logs") / "audit"  # inside the audit tree, where the session reads it
TREE_PREFIX = "fleet-audit-"
BRANCH_PREFIX = "agent/fleet-audit"
HISTORY = Path("logs") / "fix-pass.history.jsonl"
HISTORY_HOURS = 24
TAIL_BYTES = 6000  # of each text log carried in a snapshot
FAILED_HOURS = 48
SNAPSHOT_TIMEOUT = 120
# When an audit's day begins, local time: a little before the daily fire
# (`install-fleet-audit.DEFAULT_AT`; a test holds the order).
DAY_STARTS = _dt.timedelta(hours=6)
# The bundle row standing for every other PC when the tailnet could not be read.
TAILNET_UNREAD = "tailnet"
NO_WINDOW = sweep.NO_WINDOW
Runner = fleet.Runner


# --- one machine ------------------------------------------------------------------------


def tail(path: Path, size: int = TAIL_BYTES) -> str:
    """The last `size` bytes of a text file; "" when it cannot be read."""
    try:
        data = path.read_bytes()
    except OSError:
        return ""
    return data[-size:].decode("utf-8", errors="replace")


def recent_history(path: Path, now: _dt.datetime, hours: int = HISTORY_HOURS) -> list[dict]:
    """The fix pass's history lines from the last `hours`, each cut to what a reader of
    a whole day needs: what went, what waited and why."""
    since = now - _dt.timedelta(hours=hours)
    kept = []
    for line in tail(path, 2_000_000).splitlines():
        try:
            row = json.loads(line)
            when = _dt.datetime.fromisoformat(str(row.get("when", "")))
        except (ValueError, AttributeError):
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=_dt.UTC)
        if when < since:
            continue
        keep = ("when", "mode", "harness", "adopting", "sent", "held", "capped", "waiting")
        kept.append({key: row.get(key) for key in keep if key in row})
    return kept


def failed_artifacts(logs: Path, now: _dt.datetime, hours: int = FAILED_HOURS) -> list[str]:
    """The kept failures (`logs/failed/`) written in the last `hours`, newest first."""
    since = (now - _dt.timedelta(hours=hours)).timestamp()
    try:
        found = [(p.stat().st_mtime, p.name) for p in (logs / "failed").iterdir() if p.is_file()]
    except OSError:
        return []
    return [name for mtime, name in sorted(found, reverse=True) if mtime >= since]


def job_logs(logs: Path) -> dict[str, str]:
    """Each top-level log's last write, ISO. Raw, so not a verdict: a tool run by hand
    (`plug-projects.log`) or a step another PC took (`fix-pass-devkit-release.log`) writes
    one too, and its age says nothing stopped (d0cf564c). `scheduled_jobs` is the verdict."""
    out: dict[str, str] = {}
    try:
        entries = sorted(logs.glob("*.log"))
    except OSError:
        return out
    for path in entries:
        try:
            out[path.name] = _dt.datetime.fromtimestamp(path.stat().st_mtime, _dt.UTC).isoformat(
                timespec="minutes"
            )
        except OSError:
            continue
    return out


def ledger_open(root: Path) -> list[str]:
    """The open harness-defect ledger, one line per item, a person's steps marked."""
    try:
        items = triage.open_items(triage.load(root))
    except (OSError, ValueError):
        return ["(the ledger could not be read)"]
    person = triage.awaiting_person(items)
    lines = []
    for item in items:
        mark = " [AWAITS A PERSON]" if item.signature in person else ""
        lines.append(f"{item.id} {item.event} {item.project}{mark}: {item.detail[:300]}")
    return lines


def git_line(root: Path, *args: str) -> str:
    done = sweep.git_for(root)(*args)
    return done.stdout.strip() if getattr(done, "returncode", 1) == 0 else ""


def checkout_state(root: Path) -> dict[str, str]:
    """devkit's checkout here: its branch and head, and how far it trails origin."""
    base = fleet.config.home(root)
    return {
        "branch": git_line(base, "rev-parse", "--abbrev-ref", "HEAD"),
        "head": git_line(base, "rev-parse", "--short", "HEAD"),
        "behind_origin": git_line(base, "rev-list", "--count", "HEAD..origin/main"),
        "dirty": git_line(base, "status", "--porcelain")[:500],
    }


def session_rows() -> list[dict]:
    """`claude agents --json`, cut to the fields that say whether a session is alive.

    `alive` is whether a process stands behind the row (`bg_sessions.alive`): Claude
    Code keeps listing a background session whose process is gone, and the 2026-12-11
    audit read four such rows, weeks old and two of them in deleted trees, as hung."""
    keep = ("name", "state", "cwd", "startedAt", "updatedAt", "kind")
    rows = bg_sessions.listed(sweep.run_windowless)
    return [
        {**{k: row.get(k) for k in keep if k in row}, "alive": bg_sessions.alive(row)}
        for row in rows
    ]


def snapshot(root: Path = REPO_ROOT, now: _dt.datetime | None = None) -> dict[str, Any]:
    """This machine, as the auditing PC reads it: the fix pass's last day, the ledger,
    the jobs, the sessions, the checkout and the room left."""
    now = now or _dt.datetime.now(_dt.UTC)
    base = fleet.config.home(root)
    logs = base / "logs"
    workspace = projects_root.projects_root(base)
    return {
        "host": handoff.this_host(),
        "when": now.isoformat(timespec="seconds"),
        "fix_pass_mode": fix_cycle.mode_here(workspace),
        "machine_file": tail(workspace / ".devkit-machine.json", 2000),
        "available_mb": host_memory.available_mb(),
        "disk_free_gb": round(shutil.disk_usage(base).free / 1024**3, 1),
        "checkout": checkout_state(root),
        "fix_pass_log": tail(logs / "fix-pass.log"),
        "fix_pass_history": recent_history(base / HISTORY, now),
        "ledger_open": ledger_open(base),
        "failed_jobs": failed_artifacts(logs, now),
        "job_logs": job_logs(logs),
        "scheduled_jobs": schedule_health.report(),
        "friction": tail(logs / "friction.md", 3000),
        "sessions": session_rows(),
    }


# --- the fleet --------------------------------------------------------------------------


def gather(root: Path, run: Runner = fleet.spawn) -> list[dict[str, Any]]:
    """Every PC's snapshot: this one directly, each other online one over SSH, and an
    offline or unanswering one as its reason in words. A tailnet that cannot be read is a
    row of its own (`TAILNET_UNREAD`): a `note` when the fleet records named the PCs to
    ask instead (`fleet.workstations`), an `error` when nothing did, since this PC alone
    would otherwise read as the whole fleet (bdee9299, 576c241f)."""
    here = handoff.this_host()
    facts = fleet.known_here(root)
    online, offline, unread = fleet.workstations(root, run, facts)
    found: list[dict[str, Any]] = []
    for host in sorted(set(online) | {here}):
        found.append(snapshot(root) if host == here else ask(host, root, run, facts))
    found += [{"host": host, "error": fleet.OFFLINE} for host in sorted(offline)]
    if unread and set(online) - {here}:
        found.append(
            {
                "host": TAILNET_UNREAD,
                "note": "`tailscale status` failed here, so the PCs asked are those with a "
                f"fleet record, and one that is off failed its SSH: {unread}",
            }
        )
    elif unread:
        found.append(
            {
                "host": TAILNET_UNREAD,
                "error": f"`tailscale status` failed here, so no other PC was asked: {unread}",
            }
        )
    return found


def ask(host: str, root: Path, run: Runner, facts: Any) -> dict[str, Any]:
    """One other PC's `snapshot`, or why it did not give one."""
    argv = fleet.remote_for(host, root, "fleet-audit.py", "snapshot", facts=facts)
    code, out = run(argv, SNAPSHOT_TIMEOUT)
    if code != 0:
        if "can't open file" in out and "fleet-audit.py" in out:
            return {
                "host": host,
                "error": "its devkit checkout has no fleet-audit.py: it is behind",
            }
        reason = fleet.fleet_ssh.diagnose(out, host, facts) if facts else ""
        return {"host": host, "error": reason or f"ssh exited {code}: {out.strip()[-300:]}"}
    try:
        answer = json.loads(out)
    except ValueError as exc:
        return {"host": host, "error": f"answered oddly: {exc}"[:200]}
    return answer if isinstance(answer, dict) else {"host": host, "error": "answered oddly"}


def github_state(root: Path, projects: Iterable[str], now: _dt.datetime) -> dict[str, Any]:
    """What GitHub shows across every project: the tripwires tripping now, and each
    project's open PRs, oldest first."""
    workspace = projects_root.projects_root(root)
    ledger = worktree.boxes_root(workspace) / fix_ledger.LEDGER_NAME
    history = fix_stall.read_history(workspace / "devkit" / HISTORY)
    trips = fix_tripwires.tripped(workspace, list(projects), ledger, now, history=history)
    open_prs: dict[str, list[str]] = {}
    owner = fix_trigger.slug_of(workspace / "devkit").partition("/")[0]
    for name in sorted({*projects, "devkit"}):
        project_dir = workspace / name
        # A project another PC alone checks out (`[e2e] hosts`) is still listed, by
        # `owner/name` from devkit's checkout: on 2026-12-20 four projects with no
        # checkout on the auditing PC were left out, their PRs never read.
        here = project_dir.is_dir()
        if not here and not owner:
            open_prs[name] = ["(no checkout on this PC, and no GitHub owner to list it by)"]
            continue
        repo = () if here else ("-R", f"{owner}/{name}")
        listed = sweep.gh_for(project_dir if here else workspace / "devkit")(
            "pr",
            *repo,
            "list",
            "--state",
            "open",
            "--limit",
            "100",
            "--json",
            "number,title,createdAt,labels",
        )
        try:
            rows = json.loads(listed.stdout) if listed.returncode == 0 else None
        except ValueError:
            rows = None
        if not isinstance(rows, list):
            open_prs[name] = ["(gh could not list this project's PRs)"]
            continue
        rows.sort(key=lambda row: str(row.get("createdAt", "")))
        open_prs[name] = [
            f"#{row.get('number')} {str(row.get('createdAt', ''))[:16]} {str(row.get('title', ''))[:90]}"
            for row in rows
        ]
    return {
        "tripwires": [finding.headline for finding in trips.findings],
        "unread": sorted({*projects, "devkit"} - trips.read),
        "open_prs": open_prs,
    }


def earlier_prs(root: Path, today: str) -> list[dict[str, Any]] | str:
    """The last audits' PRs, newest first, bar today's; what went wrong if unreadable.

    GitHub keeps them when the tree is gone: a merged audit's tree is reaped within the
    day, so on 2026-12-23 an audit that had merged the day before read as none at all."""
    listed = sweep.gh_for(root)(
        "pr",
        "list",
        "--state",
        "all",
        "--search",
        f"head:{BRANCH_PREFIX}",
        "--limit",
        "4",
        "--json",
        "number,title,state,headRefName,createdAt,mergedAt",
    )
    # By branch, not `createdAt`: an audit caught up in the evening opens its PR on the
    # next UTC date, and the next morning's would have dropped it as its own.
    mine = branch_of(today)
    try:
        rows = json.loads(listed.stdout) if listed.returncode == 0 else None
    except ValueError:
        rows = None
    if not isinstance(rows, list):
        return f"unreadable: {(listed.stderr or '').strip()[:200]}"
    return [row for row in rows if row.get("headRefName") != mine][:3]


def previous_audit(root: Path, today: str) -> dict[str, Any]:
    """The newest earlier audit tree on this PC, and whether its session shipped anything,
    with the last audits' PRs from any PC, so the auditor audits the auditor."""
    return {**previous_tree(root, today), "prs": earlier_prs(root, today)}


def previous_tree(root: Path, today: str) -> dict[str, Any]:
    trees = sorted(
        p
        for p in (root / ".claude" / "worktrees").glob(f"{TREE_PREFIX}*")
        if p.name != f"{TREE_PREFIX}{today}"
    )
    if not trees:
        return {
            "tree": "",
            "note": "no earlier audit tree on this PC (reaped once merged, or none ran)",
        }
    tree = trees[-1]
    # The ship task moves a shipped intent aside, and the reaper removes a tree once its
    # PR merges: 2026-12-19's audit merged as #1170 and was gone, so the 2026-12-20 audit
    # was handed 2026-12-18's tree as "yesterday" and read a shipped one as dead.
    yesterday = (_dt.date.fromisoformat(today) - _dt.timedelta(days=1)).isoformat()
    return {
        "tree": tree.name,
        **(
            {}
            if tree.name == f"{TREE_PREFIX}{yesterday}"
            else {
                "note": f"no {TREE_PREFIX}{yesterday} tree on this PC: it ran on another "
                "PC, or its PR merged and its tree was reaped -- this is an older one"
            }
        ),
        "intent_left": (tree / ship_intent.INTENT_FILE).exists()
        or (tree / ship_intent.SHIPPED_FILE).exists(),
        "shipped": (tree / ship_intent.SHIPPED_FILE).exists(),
        "commits": git_line(tree, "log", "--oneline", "origin/main..HEAD")[:1000],
        "friction": tail(tree / "logs" / "friction.md", 2000),
    }


# --- the session ------------------------------------------------------------------------


def prompt(today: str, branch: str) -> str:
    """What the auditor is told. Every fix is its own to make; nothing ends at a person."""
    return (
        f"You are devkit's daily fleet auditor for {today}, a fix-pass session on the fresh "
        f"branch {branch}. {BUNDLE.as_posix()}/ holds a snapshot of every PC in the fleet "
        "(one JSON file each: its fix pass's last day, its open harness ledger, its failed "
        "jobs, its scheduler's verdict on every job (scheduled_jobs: empty is healthy; "
        "job_logs' raw last writes include tools run by hand and steps another PC took), "
        "its Claude sessions, its devkit checkout; a row named tailnet means the other PCs "
        "could not be asked, and why) and "
        "github.json (every project's open PRs and the tripwires tripping now), and "
        "previous.json (the last audit's tree on this PC, and under prs the last audits' "
        "PRs from any PC). The harness promises that nothing waits on a "
        "person: every red, stuck, held or piling thing is fixed by a fixer without anyone "
        "asking. Find every place that promise is broken today -- PRs piling up or sitting, "
        "a main red for hours, fixers sent at one problem again and again, sessions hung or "
        "dead, a scheduled job whose log stopped moving, a PC behind, unreachable or out of "
        "room, a hold or a person's step that a fixer could take, findings that never close, "
        "the same failure on several PCs, the two PCs disagreeing -- including shapes no "
        "check names. For each, find the cause in devkit's code and fix it here with a "
        "regression test, then unstick what is stuck now (gh, or ssh <host> via the fleet "
        f"config). {fix_prompts.CHECKS}"
        "Then ship as .claude/ship-intent.md says. Anything you cannot fix from this "
        "repository goes as one line in logs/friction.md, which the fix pass files and "
        "sends a devkit session at. Never end at a report to a person. If all is truly in "
        "order, ship that too: an intent whose body says so in one line, as "
        ".claude/ship-intent.md says of a tree with nothing changed, then stop. An audit "
        "that ends with no intent reads as one that died."
    )


def branch_of(today: str) -> str:
    """The branch the audit of `today` (an ISO date) ships from."""
    return f"{BRANCH_PREFIX}-{today.replace('-', '')[4:]}"


def cut_tree(root: Path, today: str) -> tuple[Path, str] | str:
    """A fresh devkit tree off origin's default branch for today's audit; its path and
    branch, or why it could not be cut."""
    branch = branch_of(today)
    tree = root / ".claude" / "worktrees" / f"{TREE_PREFIX}{today}"
    base = (
        git_line(root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD").partition("/")[2]
        or "main"
    )
    sweep.git_for(root)("fetch", "--quiet", "origin", base)
    added = sweep.git_for(root)(
        "worktree", "add", "--no-track", "-b", branch, str(tree), f"origin/{base}"
    )
    if getattr(added, "returncode", 1) != 0:
        return f"could not cut {branch}: {str(getattr(added, 'stderr', '')).strip()[-200:]}"
    return tree, branch


def write_bundle(tree: Path, machines: list[dict], github: dict, previous: dict) -> Path:
    where = tree / BUNDLE
    where.mkdir(parents=True, exist_ok=True)
    for machine in machines:
        name = "".join(
            c if c.isalnum() or c in "-_" else "_" for c in str(machine.get("host", "unknown"))
        )
        (where / f"{name}.json").write_text(json.dumps(machine, indent=2), encoding="utf-8")
    (where / "github.json").write_text(json.dumps(github, indent=2), encoding="utf-8")
    (where / "previous.json").write_text(json.dumps(previous, indent=2), encoding="utf-8")
    return where


def launch(tree: Path, text: str, run: Callable[..., Any] = sweep.run_windowless) -> str:
    """One `claude --bg` session in `tree`, as the watchdog's rescue launches one.

    With `agent_tabs.system_rules` appended to its system prompt, as every background
    session gets: without it, bypass mode's own advice to edit through heredocs won, and
    the 2026-12-11 auditor patched a script through a `python -` heredoc (9347fab3).
    """
    claude = shutil.which("claude")
    if not claude:
        return "no audit: claude is not on PATH"
    done = run(
        [
            claude,
            "--bg",
            "--name",
            f"devkit/{tree.name}",
            "--append-system-prompt",
            agent_tabs.system_rules(tree),
            "--strict-mcp-config",
            "--disallowedTools",
            "AskUserQuestion",
            "--",
            text,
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
        f"audit sent in {tree}"
        if done.returncode == 0
        else f"no audit: claude --bg exited {done.returncode}"
    )


def audit_day(now: _dt.datetime) -> str:
    """The date of the daily fire `now` (local time) belongs to, which names the claim.

    The scheduler runs a missed fire once the PC is back (`StartWhenAvailable`). Named by
    the UTC date, 2026-12-25's fire caught up at 21:45 local took 2026-12-26's claim and
    branch, though another PC had audited the 25th, and the 26th's own fire failed."""
    return (now - DAY_STARTS).date().isoformat()


def audit(root: Path, now: _dt.datetime, plan: bool = False) -> str:
    """The scheduled job: the day's claim, the bundle, the session; one line for the log.
    `now` is this PC's local time, with its offset."""
    today = audit_day(now)
    workspace = projects_root.projects_root(root)
    if fix_cycle.mode_here(workspace) != fix_cycle.DISPATCH:
        return "fleet audit: this PC's fix pass does not dispatch, so another PC audits"
    git = sweep.git_for(root)
    claim_id = f"audit-{today}"
    # Both before the claim: a PC that cannot send a session would hold the day from
    # every PC that can.
    if not plan and agent_tabs.is_elevated():
        # `agent_tabs.launch_background`'s reason: a `claude --bg` service started
        # elevated shuts every scheduled launch out until it exits.
        return "fleet audit: no audit: this process is elevated; run it unelevated"
    if not plan and fix_loop.login_refused_here(root):
        # Not a failed run: the login's own row already awaits the person.
        return "fleet audit: this PC's Claude Code login is refused, so another PC audits"
    if not plan and (why := session_budget.over(root, session_budget.AUDIT, now)):
        return f"fleet audit: {why}"
    if not plan:
        # `claim` gives a host its own claim back even finished, for a tier's retest. An
        # audit has none, and its second run would only fail on the first one's branch.
        held = job_claims.holder(git, job_claims.claim_ref(claim_id))
        if held is not None and job_claims.finished(held):
            return f"fleet audit: {today} already audited by {held.host}"
        attempt = job_claims.claim(
            git, claim_id, job_claims.AUDIT, handoff.this_host(), now.timestamp()
        )
        if not attempt.won:
            return f"fleet audit: {today} not claimed here ({attempt.outcome})"
    machines = gather(root)
    github = github_state(root, devkit_project.known_projects(), now.astimezone(_dt.UTC))
    previous = previous_audit(root, today)
    if plan:
        where = write_bundle(root, machines, github, previous)
        return f"fleet audit: bundle written in {where}; --plan sends nothing"
    cut = cut_tree(root, today)
    if isinstance(cut, str):
        return f"fleet audit: {cut}"
    tree, branch = cut
    write_bundle(tree, machines, github, previous)
    said = launch(tree, prompt(today, branch))
    session_budget.record(root, session_budget.AUDIT, today, now)
    job_claims.finish(git, claim_id, job_claims.AUDIT, handoff.this_host(), now.timestamp())
    return f"fleet audit: {said} ({fleet_size(machines)})"


def fleet_size(machines: list[dict]) -> str:
    """How many PCs the bundle holds, and whether the tailnet hid the rest."""
    pcs = [m for m in machines if m.get("host") != TAILNET_UNREAD]
    hidden = any(m.get("host") == TAILNET_UNREAD and m.get("error") for m in machines)
    unread = "; the tailnet could not be read" if hidden else ""
    return f"{len(pcs)} PC(s){unread}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("verb", choices=("snapshot", "run"))
    parser.add_argument(
        "--plan", action="store_true", help="with run: write the bundle, send nothing"
    )
    args = parser.parse_args(argv)
    if args.verb == "snapshot":
        print(json.dumps(snapshot()))
        return 0
    line = audit(REPO_ROOT, _dt.datetime.now(_dt.UTC).astimezone(), args.plan)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    LOG.write_text(line + "\n", encoding="utf-8")
    print(line)
    return 1 if "could not" in line or "no audit" in line else 0


if __name__ == "__main__":
    utf8_console.pin()
    sys.exit(main())
