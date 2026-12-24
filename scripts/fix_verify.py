#!/usr/bin/env python3
"""Hold a harness-ledger resolution to the fix it names: reopen it when that never lands.

A group is retired by a `triage-resolved` event the session writes once the fix is in
its intent -- before any PR exists, so the note names a branch. Nothing checked that
the branch ever became a merged PR. A fix left in a tree the pass could not ship, or a
PR closed unmerged, retired its group for good: the one silent way off the backlog
this ledger was built to refuse.

So each pass reads the resolutions of the last `WINDOW` that name a PR or a branch and
asks GitHub what became of it. Merged: settled, and cached so it is never asked again --
and the group's rows filed while that fix was in flight are retired against it, since
they were the defect waiting on the merge, not a recurrence (`Outcome.covered`).
Closed unmerged, or no PR at all from that branch after `UNLANDED_AFTER`: reopened
(`harness_triage.reopen`), with why -- unless a PR merged since names the group, which
is the fix gone out under another name (`named_by`). Still open: left alone -- an open PR is in flight,
and `fix_stall` owns what sits too long. A resolution naming nothing (`pr=-`) is a
not-a-defect verdict, which has no fix to land.

Tested in `tests/test_fix_verify.py`.
"""

from __future__ import annotations

import datetime as _dt
import json
import sys
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fix_trigger
import harness_triage as triage
import sweep

# What a resolution in flight *is* lives in `harness_triage`, below this module, because
# the triage CLI shows those groups as pending too and importing this module from there
# would be a cycle. Re-exported so every caller keeps one place to reach it by.
WINDOW = triage.VERIFY_WINDOW
CACHE_NAME = triage.VERIFIED_CACHE_NAME
Resolution = triage.Resolution
target = triage.target
recent = triage.recent
in_flight = triage.in_flight
_within = triage.within
_load = triage.load_settled

UNLANDED_AFTER = _dt.timedelta(days=2)

LANDED = "MERGED"
CLOSED = "CLOSED"
OPEN = "OPEN"
# A signed-out or refused `gh` says nothing about any PR (`unanswered`); a missing PR is
# an answer (`gh api` exits 1 on its 404), so it is not one of these.
_NOT_AN_ANSWER = ("auth login", "HTTP 401", "Bad credentials", "HTTP 403")


@dataclass(frozen=True)
class Pr:
    """One PR a resolution's `pr=` matched: its state, and when and where it merged.
    `commit` is its merge commit, which only `gh_lookup` reads (`fix_delivery`)."""

    state: str
    merged_at: str = ""
    url: str = ""
    commit: str = ""


PR_FIELDS = "state,mergedAt,url"

# `(where, what)` -> every PR it matches: `where` a project name or "" for every
# project, `what` a number or a head branch. The IO half, injected.
Lookup = Callable[[str, str], list[Pr]]

# A group id -> every merged PR, in any project, whose text names it. Asked only of a
# resolution about to be reopened (`named_by`).
Mentions = Callable[[str], list[Pr]]


class Unanswered(Exception):
    """A `Lookup` or `Mentions` whose `gh` failed, so its silence says nothing.

    Read as "no PR", a failure reopened 186 resolutions at once (2026-12-19, 01:04Z):
    alex-pc, on its first dispatch pass with no settled cache, asked GitHub about every
    resolution in the window -- a `gh` call each, and a search over every project for
    each that might reopen -- until GitHub's GraphQL rate limit refused the rest, and
    each fix that had merged days before (#986, #997, #1002) read as one that never
    landed. A resolution whose question went unanswered is left as it is, the pass asks
    nothing more, and the next pass asks again.
    """


@dataclass
class Outcome:
    """What one `verify` found: resolutions to reopen, and rows its merges retire.

    `covered` is `(row id, note, pr)` for each open row of a settled group that was
    filed while that group's fix was in flight -- after the resolution, before the
    merge. Such a row is the defect still on the default branch while the fix waited,
    which `pending_groups` held back for exactly that reason; left open past the merge
    it stopped being pending and read as `RECURRED ... that fix did not hold`, and the
    pass sent a session to re-prove a fix that had held (7a94f5bc).
    """

    reopen: list[tuple[str, str]] = field(default_factory=list)
    covered: list[tuple[str, str, str]] = field(default_factory=list)
    # `(resolution, the merged PR that holds its fix)` for each whose `pr=` never landed
    # but whose group a PR merged since names -- see `named_by`.
    found: list[tuple[Resolution, Pr]] = field(default_factory=list)


def _moment(stamp: str) -> _dt.datetime | None:
    """A ledger stamp or a `gh` `mergedAt` as an aware time; None when unreadable."""
    try:
        when = _dt.datetime.fromisoformat(stamp.strip())
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=_dt.UTC)


def relevant(resolution: Resolution, prs: list[Pr]) -> list[Pr]:
    """The PRs that can hold the fix `resolution` names.

    A branch name is not unique over time: the pass cuts `agent/fix-harness-ledger-0927`
    again the day after its first PR merged, so a PR from that name that merged
    *before* the resolution was written predates the fix and says nothing about it --
    counting it settled a fix the instant it was written. A number names one PR, which
    may legitimately have merged first ("already fixed by #430").
    """
    if target(resolution.pr)[0]:
        return prs
    written = _moment(resolution.stamp)
    return [
        pr
        for pr in prs
        if pr.state != LANDED
        or written is None
        or (merged := _moment(pr.merged_at)) is None
        or merged >= written
    ]


def judge(resolution: Resolution, prs: list[Pr], now: _dt.datetime) -> str:
    """Why this resolution should be reopened, "" when it stands; `LANDED` when settled."""
    states = {pr.state for pr in relevant(resolution, prs)}
    if LANDED in states:
        return LANDED
    if OPEN in states:
        return ""
    if CLOSED in states:
        return f"the PR it names ({resolution.pr}) was closed without merging"
    if _within(resolution.stamp, now, UNLANDED_AFTER):
        return ""
    return (
        f"no PR from {resolution.pr} opened or merged after this resolution, "
        f"{UNLANDED_AFTER.days} days on (if an earlier PR from it is the fix, "
        "resolve again naming that PR's number)"
    )


def landed(resolution: Resolution, prs: list[Pr]) -> Pr | None:
    """The first relevant merge: the moment the fix reached the default branch."""
    merged = [
        (when, pr)
        for pr in relevant(resolution, prs)
        if pr.state == LANDED and (when := _moment(pr.merged_at)) is not None
    ]
    return min(merged, key=lambda pair: pair[0])[1] if merged else None


def named_by(resolution: Resolution, prs: list[Pr]) -> Pr | None:
    """The first PR merged since `resolution` was made out of `prs`, those naming its group.

    A resolution's `pr=` can name the wrong branch while the fix merges anyway: 950c4a96
    named `agent/fix-harness-ledger-0927-3`, whose PR had merged that morning, while its
    fix went out from `-0927-19` as #440 -- whose body names the group, as a sweep's
    does. Reopened on the branch alone, the group sent a fixer to find #440 by hand. A PR
    merged before the resolution was written predates the fix, so it is never the one.
    """
    written = _moment(resolution.stamp)
    if written is None:
        return None
    merged = [
        (when, pr)
        for pr in prs
        if pr.state == LANDED and (when := _moment(pr.merged_at)) is not None and when >= written
    ]
    return min(merged, key=lambda pair: pair[0])[1] if merged else None


def covered(
    items: list[triage.Item], resolution: Resolution, merge: Pr
) -> list[tuple[str, str, str]]:
    """`(row id, note, pr)` for each open row of `resolution`'s group filed after the
    resolution whose run began before `merge` -- see `Outcome.covered`. A row whose run
    began after the merge is a real recurrence and stays open; so does every row when
    either time is unreadable. A row with no readable `started=` (`ran_from`) began
    when it was filed, as far as anything can tell."""
    head = {item.id: item for item in items}.get(resolution.ref)
    start, end = _moment(resolution.stamp), _moment(merge.merged_at)
    if head is None or start is None or end is None:
        return []
    note = (
        f"filed while the fix for [{resolution.ref}] ({resolution.pr}) was in flight; "
        f"it merged at {merge.merged_at}, after this row's run began"
    )
    found = []
    repo = target(merge.url)[0]
    for item in triage.open_items(items):
        when, began = _moment(item.stamp), ran_from(item, repo)
        if item.signature != head.signature or when is None or began is None:
            continue
        if start < when and began < end:
            found.append((item.id, note, merge.url or resolution.pr))
    return found


def ran_from(item: triage.Item, repo: str = "") -> _dt.datetime | None:
    """How old the code was that the run a row reports ran: its `started=`
    (`log-wrap.record_failure`), else its stamp -- or, where the merge is `repo`'s and
    `repo` is the checkout the row ran from, its `head_at=` when that is earlier.

    A scheduled job ran the code on disk when it started, so a run spanning a merge
    failed on the code before it -- 1fad5675, a scrape begun four minutes before
    social-scraper #68 merged and filed nine minutes after. And the code on disk is the
    checkout's, which has the merge only once it pulls: d7b9c8c4, a reconcile begun five
    minutes after devkit #659 merged, from a checkout still two commits behind it.
    `head_at` dates only the row's own checkout, so a merge in another repo (a project
    fix for a `collectors.py fire` row filed from devkit) is never judged by it.

    That checkout is the row's `filer=` when it names one (`fix_findings.running_code`):
    the pass's own finding is devkit's judgement, whatever project it is about. f97bc2fd,
    a stall filed against tvshell half an hour after devkit #801 merged the end of it, by
    a pass still on `origin/green` two commits behind."""
    began = _moment(item.fields.get("started", "")) or _moment(item.stamp)
    ran = item.fields.get("filer", "") or item.project
    head = _moment(item.fields.get("head_at", "")) if repo and repo == ran else None
    return min(began, head) if began and head else began


def _covered_late(
    items: list[triage.Item], resolution: Resolution, lookup: Lookup
) -> list[tuple[str, str, str]]:
    """`covered`, for a resolution already settled: the rows a checkout still behind the
    merge filed after `verify` cached it.

    42348504: #812 merged at 17:10Z and settled aeee2754; the 17:37Z pass, still on the
    release before it, filed the group once more, and nothing looked at a settled
    resolution again, so it read as a fix that did not hold. Asks GitHub only while such
    a row is open.
    """
    head = {item.id: item for item in items}.get(resolution.ref)
    start = _moment(resolution.stamp)
    if head is None or start is None:
        return []
    later = (
        _moment(item.stamp) for item in triage.open_items(items) if item.signature == head.signature
    )
    if not any(when is not None and when > start for when in later):
        return []
    try:
        merge = landed(resolution, lookup(*target(resolution.pr)))
    except Unanswered:
        return []
    return covered(items, resolution, merge) if merge else []


def verify(
    items: list[triage.Item],
    lookup: Lookup,
    cache_path: Path,
    now: _dt.datetime,
    mentions: Mentions | None = None,
) -> Outcome:
    """The resolutions to reopen and the rows a merge retires; the settled are cached.

    A covered row is cached as settled too: the fix its resolution names merged by
    construction, so it is never in flight and never asked about. Before a resolution
    is reopened, `mentions` is asked for a merged PR naming its group (`named_by`); one
    found settles it instead, and is in `Outcome.found` for the ledger to name.
    """
    settled = _load(cache_path)
    outcome = Outcome()
    for resolution in recent(items, now):
        if resolution.ref in settled:
            outcome.covered += _covered_late(items, resolution, lookup)
            continue
        try:
            prs = lookup(*target(resolution.pr))
            verdict = judge(resolution, prs, now)
            named = (
                mentions(resolution.ref)
                if verdict not in ("", LANDED) and mentions is not None
                else []
            )
        except Unanswered:
            # GitHub's silence is no verdict, and the rest would meet the same rate
            # limit or outage while spending what is left of it: next pass asks again.
            break
        if named:
            if fix := named_by(resolution, named):
                outcome.found.append((resolution, fix))
                prs, verdict = [fix], LANDED
        if verdict == LANDED:
            settled.add(resolution.ref)
            if merge := landed(resolution, prs):
                outcome.covered += covered(items, resolution, merge)
        elif verdict:
            outcome.reopen.append((resolution.ref, verdict))
    # Two resolutions of one group can cover one row; the ledger is told once.
    outcome.covered = list({entry[0]: entry for entry in outcome.covered}.values())
    settled.update(row for row, _, _ in outcome.covered)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(sorted(settled)) + "\n", encoding="utf-8")
    return outcome


def elsewhere(devkit_dir: Path) -> dict[str, str]:
    """`{project: "owner/name"}` for each registered project with no checkout here.

    The ledger is shared across PCs, so this pass verifies resolutions of projects it
    does not carry. Asked only through their checkouts, those answered nothing, and two
    tvshell groups (9b7c0a3c, ad134cbd) were reopened by desktop-b9fc8vp, which carries
    no tvshell, though tvshell #109 had merged their fix two minutes after the
    resolution. A project's repository is devkit's owner and its registered name, as
    every one is; a devkit with no readable GitHub origin asks nothing more.
    """
    owner = fix_trigger.slug_of(devkit_dir).partition("/")[0]
    if not owner:
        return {}
    return {name: f"{owner}/{name}" for name in sorted(triage.not_carried(devkit_dir))}


def _askers(root: Path, names: list[str], gh_for, remote: Mapping[str, str]):
    """`(gh, extra args)` for each of `names` this machine can ask about: through its
    checkout, else by `--repo` from `root` for one in `remote`."""
    for name in names:
        if (root / name).is_dir():
            yield gh_for(root / name), ()
        elif name in remote:
            yield gh_for(root), ("--repo", remote[name])


def rest_endpoint(what: str, repo: tuple[str, ...]) -> str:
    """The REST path that answers for PR number or head branch `what` in one repository:
    `repo` is `("--repo", "owner/name")`, or empty for the checkout `gh` runs in, whose
    `{owner}` and `{repo}` `gh api` fills in."""
    slug = repo[-1] if repo else "{owner}/{repo}"
    pulls = f"repos/{slug}/pulls"
    if what.isdigit():
        return f"{pulls}/{what}"
    owner = slug.partition("/")[0]
    return f"{pulls}?head={owner}:{urllib.parse.quote(what, safe='/')}&state=all&per_page=100"


def gh_lookup(
    root: Path, projects: list[str], gh_for, remote: Mapping[str, str] | None = None
) -> Lookup:
    """The real `Lookup`: `gh api` on the REST pulls endpoint (`rest_endpoint`), by
    number or by head branch.

    REST, not `gh pr view`/`gh pr list`: those are GraphQL, whose quota a pass asking
    about every resolution spends (2026-12-19), and REST's is separate -- a session that
    met "GraphQL: API rate limit already exceeded" had every one of these answered by
    REST (f28b2d0d). A project with no checkout here is asked by its slug when `remote`
    names it (`elsewhere`). A `gh` that could not answer (`_failed`) raises `Unanswered`
    unless another answer already settles it (`_answered`): an outage, or a pass past
    its deadline, neither retires a group nor reopens one. A 404 for a PR that does not
    exist is an answer, so a wrong number still reopens its group.
    """
    remote = remote or {}

    def prs(project: str, what: str) -> list[Pr]:
        where = [project] if project else [*projects, *remote]
        found: list[Pr] = []
        failed = False
        for gh, repo in _askers(root, list(dict.fromkeys(where)), gh_for, remote):
            done = gh("api", rest_endpoint(what, repo))
            answer = _json(done)
            failed |= _failed(done, answer)
            rows = [answer] if isinstance(answer, dict) else answer
            listed = rows if isinstance(rows, list) else []
            found += [_from_rest(r) for r in listed if isinstance(r, dict)]
        return _answered(found, failed)

    return prs


def _from_rest(row: object) -> Pr:
    """A REST pulls row as a `Pr`: REST says `closed` for a merge too, and only its
    `merged_at` tells the two apart. Anything but an object is an empty `Pr`."""
    row = row if isinstance(row, dict) else {}
    merged = str(row.get("merged_at") or "")
    state = LANDED if merged else str(row.get("state", "")).upper()
    # On a PR not merged, REST's `merge_commit_sha` is a trial merge, on no branch.
    commit = str(row.get("merge_commit_sha") or "") if merged else ""
    return Pr(state, merged, str(row.get("html_url") or ""), commit)


def gh_mentions(
    root: Path, projects: list[str], gh_for, remote: Mapping[str, str] | None = None
) -> Mentions:
    """The real `Mentions`: GitHub's search for the id over every project's merged PRs,
    those with no checkout here by `--repo` as in `gh_lookup`.

    The same outage rule as `gh_lookup`: a failed search raises `Unanswered`, and the
    reopen waits for one that answers.
    """
    remote = remote or {}

    def prs(ref: str) -> list[Pr]:
        found: list[Pr] = []
        failed = False
        names = list(dict.fromkeys([*projects, *remote]))
        for gh, repo in _askers(root, names, gh_for, remote):
            done = gh(
                "pr", "list", "--state", "merged", "--search", ref, *repo, "--json", PR_FIELDS
            )
            answer = _json(done)
            failed |= _failed(done, answer)
            found += _rows(answer)
        return _answered(found, failed)

    return prs


def unanswered(done: object) -> bool:
    """Whether a `gh` run failed without saying anything about the PR it was asked for:
    never started past a deadline or timed out (`sweep.TIMED_OUT`), GitHub or the network
    failing (`sweep.transient`), or `gh` signed out or refused. A run that exits 1
    because the PR does not exist did answer, and so did every run that exited 0."""
    code = getattr(done, "returncode", 1)
    if code == 0:
        return False
    said = f"{getattr(done, 'stderr', '') or ''}\n{getattr(done, 'stdout', '') or ''}"
    return (
        code == sweep.TIMED_OUT
        or sweep.transient(said)
        or any(word.lower() in said.lower() for word in _NOT_AN_ANSWER)
    )


def _failed(done: object, answer: object) -> bool:
    """Whether one `gh` call left its question open: `unanswered`, or exited 0 with
    output that did not parse. A refusal that is an answer -- a 404 -- is not."""
    return answer is None and (getattr(done, "returncode", 1) == 0 or unanswered(done))


def _answered(found: list[Pr], failed: bool) -> list[Pr]:
    """`found`, unless a `gh` call failed and nothing found settles the question alone.

    A failed call is not an empty answer: only a merged or an open PR is a verdict that
    no other repository's answer could change. Anything less with a call that failed
    raises `Unanswered`.
    """
    if failed and not any(pr.state in (LANDED, OPEN) for pr in found):
        raise Unanswered
    return found


def _rows(answer: object) -> list[Pr]:
    rows = answer if isinstance(answer, list) else []
    return [
        Pr(
            str(row.get("state", "")).upper(),
            str(row.get("mergedAt") or ""),
            str(row.get("url") or ""),
        )
        for row in rows
        if isinstance(row, dict)
    ]


def _json(done: object) -> object:
    """The parsed answer of one `gh` call; None when it failed or did not parse."""
    if getattr(done, "returncode", 1) != 0:
        return None
    try:
        return json.loads(getattr(done, "stdout", "") or "[]")
    except ValueError:
        return None
