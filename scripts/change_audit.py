#!/usr/bin/env python3
"""Keep the audit trail of every change, so nothing is undone or lost unseen.

Every `devkit-local-e2e` fire, after robo QA, `audit_all` brings each registered
project's trail (`change_log.py`) up to date from what this PC can read:

| stage | read from |
| --- | --- |
| the change | `gh pr list`: every PR, merged, closed or open, with the description it was given |
| CI | the default branch's PR Gate runs (`change_verdicts.ci_verdicts`) |
| E2E, Full tests, Health | this PC's tier results (`e2e_results`) |
| Deployed | this PC's deploy record (`deploy_merged`) |
| QA | robo QA's state (`qa_state`): each round names the PRs it judged |

Which PR follows which is `change_links.py`'s; what each stage said of each PR, and
how a red that went green is kept, is `change_verdicts.py`'s. **Result files have no
history**, so the trail is the history: it records each verdict as it is seen and
never drops one. It starts `BACKFILL` before its first run; a stage from before that is
what GitHub still holds, or nothing. It holds this PC's results alone: the dashboard
joins every PC's trail (`change_fleet.py`), and `list` prints only this one.

    change_audit.py run [<project>...]              # bring the trail up to date now
    change_audit.py list [<project>]                # every recent change, flags first
    change_audit.py ack <project> <number> --why    # the owner has seen this chain's flags

Tested in `tests/test_change_audit.py`.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import change_links
import change_log
import change_verdicts
import devkit_project
import qa_state
import sweep
import task_branch as tb

REPO_ROOT = Path(__file__).resolve().parents[1]

BACKFILL = _dt.timedelta(days=30)
# How far back each fire re-reads PRs, past its last read: a PR edited or merged just
# before a read is caught by the next.
OVERLAP = _dt.timedelta(days=2)
PR_LIMIT = 400
ORDER_LIMIT = 4000
PR_FIELDS = "number,title,body,url,headRefName,state,createdAt,mergedAt,closedAt,mergeCommit,author"

Git = sweep.Git


def iso(moment: _dt.datetime) -> str:
    """`moment` as the trail stamps it: UTC, to the second."""
    return moment.astimezone(_dt.UTC).isoformat(timespec="seconds")


def _out(done: object) -> str:
    ok = done is not None and getattr(done, "returncode", 1) == 0
    return str(getattr(done, "stdout", "") or "").strip() if ok else ""


def position(git: Git, base: str) -> dict[str, int]:
    """Each default-branch commit's place, oldest lowest; empty when git cannot say."""
    shas = _out(git("rev-list", "--first-parent", f"-n{ORDER_LIMIT}", f"origin/{base}")).split()
    return {sha: len(shas) - n for n, sha in enumerate(shas)}


def read_prs(gh: Git, since: str) -> list[dict]:
    """Every PR updated on or after `since`'s day, as GitHub describes it."""
    search = f"updated:>={since[:10]}"
    args = ("--state", "all", "--limit", str(PR_LIMIT), "--search", search, "--json", PR_FIELDS)
    done = gh("pr", "list", *args)
    try:
        listed = json.loads(_out(done) or "[]")
    except ValueError:
        return []
    return [pr for pr in listed if isinstance(pr, dict)] if isinstance(listed, list) else []


def read_direct(git: Git, base: str, since: str) -> list[tuple[str, str, str]]:
    """`(sha, when, subject)` of each default-branch commit since `since` with no PR."""
    fmt = "--format=%H%x09%cI%x09%s"
    found = []
    for line in _out(
        git("log", "--first-parent", f"--since={since}", fmt, f"origin/{base}")
    ).splitlines():
        sha, _, rest = line.partition("\t")
        when, _, subject = rest.partition("\t")
        if sha and not change_links.PR_NUMBER.search(subject):
            found.append((sha, when, subject))
    return found


@dataclass(frozen=True)
class Seams:
    """What `audit` reaches outside itself."""

    root: Path = REPO_ROOT
    git_for: Callable[[Path], Git] = sweep.git_for
    gh_for: Callable[[Path], Git] = sweep.gh_for
    now: Callable[[], _dt.datetime] = field(default=lambda: _dt.datetime.now(_dt.UTC))


def gather(log: dict, git: Git, gh: Git, base: str, now: _dt.datetime) -> int:
    """Every PR and direct commit since the last read into `log`; how many PRs were read."""
    log["since"] = log["since"] or iso(now - BACKFILL)
    fetched = change_log.parse_time(log.get("fetched")) if log.get("fetched") else None
    since = iso(fetched - OVERLAP) if fetched else log["since"]
    records = log["records"]
    prs = read_prs(gh, since)
    for pr in prs:
        stamp = max(str(pr.get("createdAt") or ""), str(pr.get("mergedAt") or ""))
        if f"#{pr.get('number')}" in records or stamp >= log["since"]:
            change_links.upsert_pr(records, pr)
    for sha, when, subject in read_direct(git, base, since):
        change_links.upsert_direct(records, sha, when, subject)
    return len(prs)


def audit(project: str, checkout: Path, seams: Seams) -> tuple[dict, str]:
    """Bring one project's trail up to date: `(its log, the line to print)`."""
    log = change_log.load(project, seams.root)
    git, gh = seams.git_for(checkout), seams.gh_for(checkout)
    base = tb.detect_default_branch(git, fallback="main")
    place = position(git, base)
    if not place:
        return log, f"{project}: origin/{base} unread; the trail waits"
    now = seams.now()
    read = gather(log, git, gh, base, now)
    qa_file = qa_state.project_dir(project, seams.root) / qa_state.STATE_FILE
    state = qa_state.load(project, seams.root) if qa_file.is_file() else None
    if state is not None and not log.get("qa_start"):
        log["qa_start"] = state.qa_through
    change_links.link(log["records"], state.history if state else [])
    verdicts, has = change_verdicts.tier_verdicts(project, seams.root)
    ci = change_verdicts.ci_verdicts(gh, base)
    log["tiers"] = {**has, "ci": bool(ci) or bool(log["tiers"].get("ci")), "qa": state is not None}
    change_verdicts.apply(log, place, [*ci, *verdicts])
    if state is not None:
        change_verdicts.apply_qa(log, state, place)
    log["fetched"] = iso(now)
    return log, f"{project}: {read} PR(s) read, {len(log['records'])} in the trail"


def audit_all(checkouts: Path, names: Iterable[str], seams: Seams) -> list[str]:
    """Every project in `names` checked out here, audited and saved; the lines printed.
    One project's failure is its own line, never the end of the rest."""
    lines = []
    for name in names:
        checkout = checkouts / name
        if not (checkout / ".git").exists():
            continue
        try:
            log, line = audit(name, checkout, seams)
            change_log.save(log, seams.root)
        except (OSError, ValueError, KeyError, TypeError) as exc:  # its line is its report
            line = f"{name}: the trail was not brought up to date -- {type(exc).__name__}: {exc}"
        print(f"changes {line}", flush=True)
        lines.append(line)
    return lines


# --- the CLI ---------------------------------------------------------------------------------


def cmd_run(args: argparse.Namespace) -> int:
    """`run`: bring the named projects' trails, or every project's, up to date now."""
    import project_registry

    names = args.projects or devkit_project.known_projects()
    audit_all(project_registry.projects_root(), names, Seams())
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    """`list`: every recent change, the flagged first."""
    seen = change_log.view()
    for chain in sorted(seen["changes"], key=lambda c: (not c["flags"], c["last"])):
        if args.project and chain["project"] != args.project:
            continue
        stages = " ".join(
            f"{change_log.STAGE_NAMES[s]}={chain['stages'][s]['status']}" for s in change_log.STAGES
        )
        print(f"{chain['project']} {chain['key']} [{chain['state']}] {chain['title']} -- {stages}")
        for member in chain["members"][1:]:
            print(f"    {member['key']} {member['kind']}: {member['title']} ({member['link_why']})")
        for flag in chain["flags"]:
            print(f"    FLAG {flag['text']} ({flag['detail']})")
    return 0


def cmd_ack(args: argparse.Namespace, root: Path = REPO_ROOT) -> int:
    """`ack`: record that the owner has seen a chain's flags, and why they stand."""
    log = change_log.load(args.project, root)
    records = log["records"]
    key = change_log.root_of(records, f"#{args.number}")
    if key not in records or not args.why.strip():
        print(
            f"change_audit: no #{args.number} in {args.project}'s trail, or no --why",
            file=sys.stderr,
        )
        return 2
    now = _dt.datetime.now(_dt.UTC)
    raised = change_log.flags(log, change_log.chains(records)[key], now)
    said = [flag["text"] for flag in raised]
    records[key]["acked"] = {"at": iso(now), "why": args.why.strip(), "flags": said}
    change_log.save(log, root)
    print(f"{args.project} {key}: every flag raised so far is marked as seen")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """The CLI's arguments."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="bring the trail up to date now")
    run.add_argument("projects", nargs="*")
    listing = sub.add_parser("list", help="every recent change, flags first")
    listing.add_argument("project", nargs="?")
    ack = sub.add_parser("ack", help="mark a chain's flags as seen")
    ack.add_argument("project")
    ack.add_argument("number", type=int)
    ack.add_argument("--why", required=True)
    return parser


COMMANDS = {"run": cmd_run, "list": cmd_list, "ack": cmd_ack}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return COMMANDS[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
