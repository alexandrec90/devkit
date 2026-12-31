#!/usr/bin/env python3
"""The harness-defect ledger's open backlog, as one failure for the fix pass.

`harness_triage.py` reads the ledger the `/triage-harness` skill worked by hand. Every
entry on it is a devkit defect, whichever project filed it, so it rides in the one
devkit session with everything else harness-shaped rather than waiting for a person to
run the skill. The signature is one line per group and the sha is the digest of the
open groups: the dispatch ledger sends nothing twice at the same backlog and looks again
when a new group opens or a session retires one -- not each time an open group recurs,
which a job filing every failed run does dozens of times a day. The groups go to the
session as evidence, `harness_triage.render`'s own text under `logs/gate/`, beside a
copy of each group's `artifact=` file (`copy_artifact`).

**A group is worked on one PC.** Its signature leaves the host out, so one defect filed
on two PCs is one group on both, and each PC's session at its own ledger
(`fix_claims.own_ledger_claim`) sent a fixer at it: d11693af was worked on two branches
at once (5ca4d1d2). So each group carries a claim across PCs (`group_claim`), which
`fix_claims.Turn.held` takes before the session goes, and a group a peer holds
(`peer_held`) is shown but sent from here no more. The claim is not handed back when
the session ends: its resolution reaches the peer by `ledger_mirror.py`, and until the
TTL a group the fix did not retire waits for the PC that holds it, which sends again.
A group about an acceptance check is claimed by that check (`group_claims`), so the robo
QA of a change to it holds the group too, on this PC as on any other.
Two rows of different text with one cause are still two claims, so a session is told what
the fixers on other PCs hold (`at_work_elsewhere`).

Tested in `tests/test_fix_backlog.py`.
"""

from __future__ import annotations

import datetime as _dt
import functools
import hashlib
import json
import re
import shutil
import sys
import time
from collections.abc import Callable, Container, Mapping
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import broken_pr_menu as menu
import fix_checks
import fix_cycle
import fix_findings
import fix_ledger
import fix_plan
import gate_evidence
import harness_triage as triage
import job_claims
import project_registry
import sweep
import task_branch as tb

# `log-wrap.py`'s kept copy says when it was written in its header (`artifact_body`).
WHEN_PREFIX = "# when:"
WHEN_LINES = 8
WHEN_SLACK = _dt.timedelta(minutes=5)

# How a group's claim id starts (`group_claim`), in devkit's repository.
GROUP_CLAIM = "ledger-"
# The fetch of the peers' group claims, once a pass with an open group.
PEER_READ_SECONDS = 20
# How much of another PC's row, and of the note that resolved it, a session is shown.
SAID_WIDTH = 300


# The rows a session is sent for, since 2026-12-28: work that could be lost, delivery that
# has stopped, and a project's problem its own fixers could not move, which is held until
# its row here is resolved (`fix_budget._escalate`). Before, every row sent one, and the ledger filed as fast as sessions
# closed it: 221 fixes in two weeks, 59% of them to code under a week old, 42 of them to
# the detector that files friction. devkit's own red gate is no row and sends as ever.
LOSES_WORK = ("unsaved-tree", "stranded-tree", "stranded-box", "stranded-checkout")
STOPS_DELIVERY = ("pass-step-crashed", "ship-refused")
HOLDS_A_PROJECT = (
    "fixers-exhausted",
    "blind-evidence",
    "fixer-blocked",
    "after-merge-failed",
    fix_checks.KIND,
)
# A dashboard that has failed to start for half an hour, Docker being down included
# (`dashboard_failures.KIND`): the owner asked for a fixer at it on 2026-12-29.
KEEPS_A_PAGE_DOWN = ("dashboard-down",)
SENDING_KINDS = frozenset(LOSES_WORK + STOPS_DELIVERY + HOLDS_A_PROJECT + KEEPS_A_PAGE_DOWN)
DELIVERY_JOBS = re.compile(r"Scheduled: (Ship|Devkit Release|Upgrade Projects|After Merge)\b")


def sends(item: triage.Item) -> bool:
    """Whether a session is sent at this row."""
    if item.event == fix_findings.FINDING:
        return item.fields.get("detail", "").partition(":")[0] in SENDING_KINDS
    if item.event == "scheduled-job-failed":
        return any(DELIVERY_JOBS.search(value) for value in item.fields.values())
    return False


def group_claim(signature: tuple[str, ...]) -> str:
    """The claim across PCs of the group `signature` names: host-free, as it is."""
    digest = hashlib.sha256("\t".join(signature).encode("utf-8")).hexdigest()
    return f"{GROUP_CLAIM}{digest[: fix_ledger.KEY_DIGEST]}"


def group_claims(signature: tuple[str, ...], members: list[triage.Item]) -> tuple[str, ...]:
    """What a session at this group claims: each acceptance check its rows are about
    (`fix_checks.claim_of`), which a robo QA session claims too, else `group_claim`.

    Read off every row and not the signature, which is cut at `triage.SIGNATURE_WIDTH`,
    inside the check's name."""
    checks = dict.fromkeys(fix_checks.claim_named(item.detail) for item in members)
    checks.pop("", None)
    return tuple(checks) or (group_claim(signature),)


def peer_held(git: sweep.Git, host: str, now: float | None = None) -> dict[str, str]:
    """`claim id -> holder` of each group claim another PC holds and has not let lapse.

    A fetch that fails reads as none held: the claim at send time still stops a second
    fixer, and this read only keeps a peer's group out of the session sent from here.
    """
    pattern = f"{job_claims.CLAIM}{GROUP_CLAIM}*"
    with sweep.until(time.monotonic() + PEER_READ_SECONDS):
        fetched = git("fetch", "--quiet", "--prune", "origin", f"+{pattern}:{pattern}")
    if fetched.returncode != 0:
        return {}
    now = time.time() if now is None else now
    return {
        ref.name.removeprefix(job_claims.CLAIM): ref.host
        for ref in job_claims.read_refs(git, pattern)
        if ref.host
        and ref.host != host
        and (job_claims.finished(ref) or not job_claims.expired(ref, job_claims.HARNESS, now))
    }


def peer_held_here(devkit_dir: Path) -> dict[str, str]:
    """`peer_held` of this machine, read through the devkit checkout `devkit_dir`."""
    return peer_held(sweep.git_for(devkit_dir), triage.harness_events.host_name())


def peer_groups(
    live: list[triage.Item],
    devkit_dir: Path,
    held: Callable[[], Mapping[str, str]] | None = None,
) -> dict[tuple[str, str, str, str], str]:
    """`signature -> holder` of each group of `live` whose claim another PC holds:
    `held`'s, else `peer_held_here`'s. Nothing open asks nobody."""
    if not live:
        return {}
    peers = held() if held is not None else peer_held_here(devkit_dir)
    return {
        sig: peers[claim]
        for sig, members in triage.groups(live)
        for claim in group_claims(sig, members)
        if claim in peers
    }


def ledger_failure(
    devkit_dir: Path,
    root: Path,
    in_flight: Mapping[str, str] | None = None,
    gh_for: Callable[[Path], Callable[..., object]] = sweep.gh_for,
    held: Callable[[], Mapping[str, str]] | None = None,
) -> fix_plan.Failure | None:
    """The open backlog as a `LEDGER` failure with its groups as evidence; None when empty.

    Only a row that `sends` is in it at all: the rest stay open on the ledger, listed by
    `harness_triage.py` and the dashboard for whoever wants to read them, and send nobody.

    A group whose fix is still in flight (`in_flight`, `fix_verify.in_flight`'s) is shown
    as pending and sends nothing: its new rows are the defect waiting on a merge, and
    each one used to change the sha and send a session to re-prove it (d677ea57). One
    awaiting a person (`triage.awaiting_person`) sends nothing either: its step is one no
    fixer can take, and the one sent at a hung `WslService` could only re-check it
    (aa6a9022). Nor does one another PC's fixer holds (`held`, `peer_held`'s by default).
    A group naming a branch with an open PR names the PR too (`open_prs`).
    A peer's rows are in it when that peer drains nothing itself (`triage.peer_items`);
    what any other peer's fixer holds is named after them (`at_work_elsewhere`).
    """
    history = triage.load(devkit_dir, peers=True)
    items = triage.open_items(history)
    pending = triage.pending_groups(history, in_flight or {})
    person = triage.awaiting_person(items)
    items = list(filter(sends, items))
    live = [i for i in items if i.signature not in pending and i.signature not in person]
    read = functools.cache(held or functools.partial(peer_held_here, devkit_dir))
    elsewhere = peer_groups(live, devkit_dir, read)
    live = [i for i in live if i.signature not in elsewhere]
    if not live:
        return None
    grouped = triage.groups(live)
    signature = tuple(
        f"{members[0].event} {members[0].project} [{members[0].id}] x{len(members)}"
        for _, members in grouped
    )
    # Keyed on the groups -- each by its earliest row -- not on every open row: a job
    # filing each failed run puts ~96 rows a day in one group, and each one sent a session.
    firsts = sorted(min(members, key=lambda item: item.stamp).id for _, members in grouped)
    ids = hashlib.sha256("\n".join(firsts).encode()).hexdigest()
    failure = fix_plan.Failure(
        kind=fix_plan.LEDGER,
        project=fix_cycle.DEVKIT,
        number=0,
        title=f"{len(grouped)} open group(s) on the harness-defect ledger",
        url="",
        base=tb.detect_default_branch(sweep.git_for(devkit_dir), fallback="main"),
        sha=ids[: fix_ledger.KEY_DIGEST],
        workflow="harness ledger",
        signature=signature,
        claims=tuple(
            dict.fromkeys(claim for sig, members in grouped for claim in group_claims(sig, members))
        ),
    )
    where = root / gate_evidence.evidence_slot(failure)
    shutil.rmtree(where, ignore_errors=True)
    where.mkdir(parents=True, exist_ok=True)
    shown = [i for i in items if i.signature not in elsewhere]
    text = triage.render(shown, history, pending, prs=open_prs(devkit_dir, grouped, gh_for))
    text += held_elsewhere(items, elsewhere)
    text += at_work_elsewhere(read(), lambda: triage.load(devkit_dir, every=True), elsewhere)
    text += copied_beside(grouped, devkit_dir, where)
    (where / triage.ARTIFACT.name).write_text(text, encoding="utf-8")
    return replace(failure, evidence=str(where))


def copied_beside(
    grouped: list[tuple[tuple[str, str, str, str], list[triage.Item]]],
    devkit_dir: Path,
    where: Path,
) -> str:
    """Copy each group's artifact into `where` (`copy_artifact`); the lines saying what
    was copied, or why not, or "" when no group names one."""
    copied = [copy_artifact(members[0], devkit_dir, where) for _, members in grouped]
    notes = [line for line in copied if line]
    if not notes:
        return ""
    return "\ncopied beside this file, as they were when the pass read the ledger:\n" + "".join(
        f"  {line}\n" for line in notes
    )


def held_elsewhere(
    items: list[triage.Item], elsewhere: Mapping[tuple[str, str, str, str], str]
) -> str:
    """The lines naming each open group another PC's fixer holds, so its session leaves
    them alone; "" when there is none."""
    if not elsewhere:
        return ""
    lines = [
        f"  [{members[0].id}] {sig[0]} {sig[2]} x{len(members)} -- "
        f"{elsewhere[sig]}'s fixer holds it: {members[0].detail}\n"
        for sig, members in triage.groups(items)
        if sig in elsewhere
    ]
    who = "another PC's fixer or a robo QA session"
    return f"\nheld by {who}, not this session's to work:\n" + "".join(lines)


def held_lines(holder: str, newest: triage.Item, done: list[triage.Item]) -> list[str]:
    """One group's lines in `at_work_elsewhere`: who holds it, what its `newest` row said,
    and the last of the resolutions `done` that retired it."""
    lines = [f"  [{newest.id}] {holder}: {newest.detail[:SAID_WIDTH]}\n"]
    if cause := newest.fields.get("said") or newest.fields.get("cause"):
        lines.append(f"    said: {cause[:SAID_WIDTH]}\n")
    if tried := triage.fixes_tried(done):
        _, pr, _, note = tried[-1]
        lines.append(f"    resolved, PR or branch {pr or 'unnamed'}: {note[:SAID_WIDTH]}\n")
    return lines


def at_work_elsewhere(
    peers: Mapping[str, str],
    rows: Callable[[], list[triage.Item]],
    shown: Container[tuple[str, str, str, str]] = (),
) -> str:
    """The lines naming each group of `rows` (every PC's shard) whose claim another PC
    holds, bar those `shown` already; "" when there is none.

    A claim matches one row's text, so a failure and the acceptance check that measures it
    are two (a5061f2f): on 2026-12-28 two PCs' fixers worked one Android Studio failure
    that way, and neither was told of the other. Only a reader can see that two rows share
    a cause, so the session is shown what the others hold. One its fixer has resolved is
    listed too, with the PR: the claim outlives that session, and its fix may not be
    merged where this tree was cut."""
    if not peers:
        return ""
    history = rows()
    fixes = triage.past_fixes(history)
    still_open = {item.signature for item in triage.open_items(history)}
    lines = []
    for sig, members in triage.groups([i for i in history if i.event in triage.TRIAGE_EVENTS]):
        holder = next((peers[c] for c in group_claims(sig, members) if c in peers), "")
        if holder and sig not in shown:
            done = [] if sig in still_open else fixes.get(sig, [])
            lines += held_lines(holder, members[-1], done)
    if not lines:
        return ""
    return (
        "\nheld by other PCs' fixers or a robo QA session, and not this session's to work. If a "
        "group above has the same cause as one of these, that session has the cause: read its "
        "branch or PR, fix only what it leaves, and name it in the intent:\n" + "".join(lines)
    )


def open_prs(
    devkit_dir: Path,
    grouped: list[tuple[tuple[str, str, str, str], list[triage.Item]]],
    gh_for: Callable[[Path], Callable[..., object]] = sweep.gh_for,
) -> dict[str, str]:
    """`branch -> what its open PR is`, for each branch a group names that has one
    (`triage.named_branches`), looked up in devkit and in the group's own project.

    Only named branches are asked about, so a backlog naming none costs no `gh` call. A
    `gh` that cannot answer names no PR: the group still reaches its session as before.
    """
    workspace = project_registry.projects_root(devkit_dir)
    found: dict[str, str] = {}
    for _, members in grouped:
        homes = [home for home in (devkit_dir, workspace / members[0].project) if home.is_dir()]
        for branch in triage.named_branches(members):
            for home in dict.fromkeys(homes):
                if branch not in found and (said := open_pr(gh_for(home), branch)):
                    found[branch] = said
    return found


def open_pr(gh: Callable[..., object], branch: str) -> str:
    """`#N <url> -- <its gate>` for `branch`'s open PR, or "" when it has none."""
    fields = "number,url,statusCheckRollup"
    try:
        done = gh(
            "pr", "list", "--head", branch, "--state", "open", "--limit", "1", "--json", fields
        )
        rows = json.loads(getattr(done, "stdout", "") or "[]")
    except (OSError, ValueError):  # no `gh` on PATH, or an answer that is not JSON
        return ""
    if getattr(done, "returncode", 1) != 0 or not isinstance(rows, list) or not rows:
        return ""
    row = rows[0]
    if not isinstance(row, dict) or not row.get("number"):
        return ""
    failed = menu.failing_checks(row.get("statusCheckRollup"))
    gate = f"its gate is red ({failed} failing)" if failed else "no failing check"
    url = f" {row['url']}" if row.get("url") else ""
    return f"#{row['number']}{url} -- {gate}"


def artifact_path(item: triage.Item, devkit_dir: Path) -> Path | None:
    """The file a row's `artifact=` names, when it exists: relative to the checkout whose
    `logs/` the job wrote -- devkit's own, or the project's beside it in the workspace."""
    ref = item.fields.get("artifact", "").strip(" -")
    if not ref:
        return None
    path = Path(ref)
    if not path.is_absolute():
        home = (
            devkit_dir
            if item.project == fix_cycle.DEVKIT
            else project_registry.projects_root(devkit_dir) / item.project
        )
        path = home / path
    return path if path.is_file() else None


def later_failure(source: Path, stamp: str) -> str | None:
    """The `# when:` of `source` when it is not the failure filed at `stamp`, else None.

    96d2638e / e711daa0: a row older than `log-wrap.py`'s per-failure copies names the
    job's `.failed.log`, which the job's next failure overwrites, and five groups were
    each handed the newest one labelled as their own. `log-wrap` stamps the file in local
    time just before it files the row in UTC, so the two agree to within `WHEN_SLACK`. A
    file with no stamp, or a row whose stamp does not parse, is not judged.
    """
    try:
        with source.open(encoding="utf-8", errors="replace") as f:
            head = [next(f, "") for _ in range(WHEN_LINES)]
        filed = _dt.datetime.fromisoformat(stamp)
    except (OSError, ValueError):
        return None
    for line in head:
        if line.startswith(WHEN_PREFIX):
            written = line[len(WHEN_PREFIX) :].strip()
            try:
                local = _dt.datetime.strptime(written, "%Y-%m-%d %H:%M:%S").astimezone()
            except ValueError:
                return None
            if filed.tzinfo is None:
                filed = filed.replace(tzinfo=_dt.UTC)
            return None if abs(local - filed) <= WHEN_SLACK else written
    return None


def copy_artifact(item: triage.Item, devkit_dir: Path, where: Path) -> str:
    """Copy `item`'s artifact into the evidence slot `where`; the line saying so, or "".

    8751095b: a scheduled job's ledger group reached its session as the triage text alone,
    and the failed run's kept output -- which named the 240 s timeout -- was found only by
    searching the devkit checkout's `logs/`. The copy is named for the group, so two
    projects' `collector.log` cannot overwrite each other, and is taken now because the
    job rewrites its `.failed.log` on its next failure.
    """
    source = artifact_path(item, devkit_dir)
    if source is None:
        return ""
    if (written := later_failure(source, item.stamp)) is not None:
        return (
            f"[{item.id}] {source} not copied: it holds the failure of {written}, not this "
            "group's -- its cause/said lines are the evidence"
        )
    name = f"{item.id}-{source.name}"
    try:
        shutil.copyfile(source, where / name)
    except OSError as exc:
        return f"[{item.id}] {source} could not be copied: {exc}"
    return f"[{item.id}] {name} <- {source}"
