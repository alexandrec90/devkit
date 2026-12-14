#!/usr/bin/env python3
"""What each stage said of each change, put on the change trail's records.

`change_audit.py` reads the verdicts (`ci_verdicts`, `tier_verdicts`, robo QA's state)
and hands them here. **A verdict counts for every PR it contains.** The default branch
is squash-merged, so it is one line of commits, and a run at commit S judged every PR
merged at or before S: `place` is each commit's position on that line, oldest lowest.

**A verdict is never overwritten, only followed** (`record_verdict`): a PR keeps the
first verdict it got, a red that later turns green keeps the red in its `history`, and
the PR merged in between that turned it (`fixer`) is linked into the red PR's chain.
**A red is the first verdict only of the PRs merged since the stage's last one**
(`apply`): a PR from before the trail began is never blamed for a red it merely sits
under.

Tested in `tests/test_change_verdicts.py`.
"""

from __future__ import annotations

import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import change_links
import change_log
import deploy_merged
import e2e_results
import gate_evidence
import qa_state
import robo_qa
import sweep
from change_log import FAILED, NA, PASSED, REPORTED

TIERS = {"e2e": e2e_results.E2E, "medium": e2e_results.MEDIUM, "health": e2e_results.HEALTH}
RUN_LIMIT = 30
DETAIL_KEPT = 1500


@dataclass(frozen=True)
class Verdict:
    """One stage's verdict at one commit."""

    stage: str
    sha: str
    status: str
    at: str
    detail: str = ""


def ci_verdicts(gh: sweep.Git, base: str) -> list[Verdict]:
    """The PR Gate's verdicts on the default branch; a run that judged nothing is none."""
    found = []
    for run in gate_evidence.default_branch_runs(gh, base, limit=RUN_LIMIT):
        conclusion = str(run.get("conclusion", "")).lower()
        if str(run.get("status", "")) != "completed" or conclusion in gate_evidence.NO_VERDICT:
            continue
        status = PASSED if conclusion == "success" else FAILED
        url = str(run.get("url", ""))
        detail = url if status == PASSED else f"{conclusion}: {url}"
        found.append(
            Verdict(
                "ci", str(run.get("headSha", "")), status, str(run.get("createdAt", "")), detail
            )
        )
    return found


def tier_verdicts(project: str, root: Path) -> tuple[list[Verdict], dict[str, bool]]:
    """This PC's tier and deploy verdicts, and which of those stages have any result."""
    found, has = [], {}
    for stage, tier in TIERS.items():
        result = e2e_results.read(project, root, tier)
        has[stage] = result is not None
        if result is None or result.status == e2e_results.SKIPPED:
            continue
        detail = " ".join(result.signature) or result.reason
        found.append(
            Verdict(stage, result.sha, result.status, result.finished, detail[:DETAIL_KEPT])
        )
    deployed = deploy_merged.read(project, root)
    has["deploy"] = deployed is not None
    if deployed is not None:
        found.append(
            Verdict("deploy", deployed.sha, deployed.status, deployed.finished, deployed.reason)
        )
    return found, has


def fixer(records: dict, place: dict[str, int], red: dict, span: tuple[int, int]) -> dict | None:
    """The PR that turned `red`'s red green, merged inside `span`: one in `red`'s own
    chain, else the newest fixer's or robo QA's PR there."""
    low, high = span
    between = [
        r
        for r in records.values()
        if r.get("state") == change_log.MERGED and low < place.get(str(r.get("sha")), -1) <= high
    ]
    chain = change_log.root_of(records, red["key"])
    named = [r for r in between if r is not red and change_log.root_of(records, r["key"]) == chain]
    fixes = [r for r in between if r.get("kind") in (change_log.FIX, change_log.QA_FIX)]
    pool = named or fixes
    return max(pool, key=lambda r: place.get(str(r.get("sha")), -1)) if pool else None


def _entry(verdict: Verdict) -> dict:
    return {
        "status": verdict.status,
        "sha": verdict.sha,
        "at": verdict.at,
        "detail": verdict.detail,
    }


def _past(seen: dict) -> dict:
    return {key: seen[key] for key in ("status", "sha", "at", "detail") if key in seen}


def record_verdict(records: dict, record: dict, verdict: Verdict, place: dict[str, int]) -> None:
    """Put `verdict` on `record`: its first verdict, a green where none was known, or a
    red turned green, with the PR that turned it."""
    seen = record["stages"].get(verdict.stage)
    if seen is None:
        record["stages"][verdict.stage] = {**_entry(verdict), "history": []}
        return
    if verdict.status != PASSED or seen.get("status") not in (FAILED, NA):
        return
    history = [*seen.get("history", []), _past(seen)]
    if seen.get("status") == NA:
        record["stages"][verdict.stage] = {**_entry(verdict), "history": history}
        return
    span = (place.get(str(seen.get("sha")), -1), place.get(verdict.sha, -1))
    if verdict.stage != "qa" and span[1] <= span[0]:
        return
    turned = fixer(records, place, record, span)
    if turned is not None:
        name = change_log.STAGE_NAMES[verdict.stage]
        why = f"{name} red at {str(seen.get('sha', ''))[:9]}: {seen.get('detail', '')}"
        change_links.set_link(turned, change_log.root_of(records, record["key"]), why, records)
    fixed_by = turned["key"] if turned is not None else ""
    record["stages"][verdict.stage] = {**_entry(verdict), "history": history, "fixed_by": fixed_by}


def _unblamed(verdict: Verdict) -> dict:
    name = change_log.STAGE_NAMES[verdict.stage]
    detail = f"merged before this trail's first {name} verdict, a red at {verdict.sha[:9]}: not blamed on it"
    return {"status": NA, "sha": verdict.sha, "at": verdict.at, "detail": detail, "history": []}


def apply(log: dict, place: dict[str, int], verdicts: Iterable[Verdict]) -> None:
    """Every verdict on every merged PR its commit contains, oldest verdict first.

    A green at S is true of every PR at or below S. A red is the first verdict only of
    the PRs merged since the stage's last verdict (`log["through"]`); an older PR with
    no verdict is told it was not blamed, until a green contains it.
    """
    records = log["records"]
    through: dict[str, str] = log.setdefault("through", {})
    merged = sorted(
        (
            r
            for r in records.values()
            if r.get("state") == change_log.MERGED and r.get("sha") in place
        ),
        key=lambda r: place[r["sha"]],
    )
    for verdict in sorted(verdicts, key=lambda v: (place.get(v.sha, -1), v.at)):
        at = place.get(verdict.sha)
        if at is None:
            continue
        low = place.get(through.get(verdict.stage, ""))
        for record in (r for r in merged if place[r["sha"]] <= at):
            blamed = low is not None and place[record["sha"]] > low
            if verdict.status == FAILED and not blamed and verdict.stage not in record["stages"]:
                record["stages"][verdict.stage] = _unblamed(verdict)
            else:
                record_verdict(records, record, verdict, place)
        if low is None or at > low:
            through[verdict.stage] = verdict.sha


def apply_qa_rounds(records: dict, state: qa_state.State, place: dict[str, int]) -> None:
    """Each robo QA round on the PRs it named, and each report on the batch it gave up on."""
    for entry in state.history:
        status = PASSED if entry.get("result") == robo_qa.PASS else FAILED
        why = str(entry.get("why", ""))[:DETAIL_KEPT]
        verdict = Verdict("qa", str(entry.get("target", "")), status, str(entry.get("at", "")), why)
        for number in entry.get("prs") or []:
            if record := records.get(f"#{number}"):
                record_verdict(records, record, verdict, place)
    for report in state.reports:
        for pr in report.get("prs") or []:
            if (record := records.get(f"#{pr.get('number')}")) is not None:
                seen = record["stages"].get("qa") or {}
                record["stages"]["qa"] = {
                    **seen,
                    "status": REPORTED,
                    "at": str(report.get("at", "")),
                    "detail": str(report.get("why", ""))[:DETAIL_KEPT],
                }


def qa_note(state: qa_state.State, record: dict, at: int, marks: tuple[int, int]) -> str:
    """Where a PR with no QA round stands with robo QA, given where QA started and where
    it is QA'd through (`marks`)."""
    start, through = marks
    out = record.get("number") in {pr.get("number") for pr in state.prs}
    if at <= start:
        return "before robo QA started here"
    if at <= through:
        return "before robo QA's records: no round names it"
    if out and state.status == qa_state.QA:
        return "a QA session is checking it now"
    if out and state.status == qa_state.FIXING:
        return f"QA failed; its fix is in the tiers: {state.why[:300]}"
    return "waits for every tier to pass, then QA"


def apply_qa(log: dict, state: qa_state.State, place: dict[str, int]) -> None:
    """Robo QA's rounds, and a note on every other PR of where it stands with QA."""
    records = log["records"]
    apply_qa_rounds(records, state, place)
    marks = (place.get(log.get("qa_start", ""), -1), place.get(state.qa_through, -1))
    for record in records.values():
        at = place.get(str(record.get("sha")), -1)
        if record["stages"].get("qa") or at < 0:
            record.pop("qa_note", None)
        else:
            record["qa_note"] = qa_note(state, record, at, marks)
