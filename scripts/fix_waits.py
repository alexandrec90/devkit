#!/usr/bin/env python3
"""What a `Waits on:` line names, read: a pull request, or a site that stopped answering.

A fixer whose failure is another site's outage had no way to say so but "blocked", and
9266f124 is what that cost: d2runewizard.com answered 200 with an empty body, d2-trader's
live-site test went red, and its correct report was escalated to a devkit session that
could no more mend that site than the fixer could. So the line takes the URL that has to
answer again, the pass holds the problem while it does not, and once it does the red run
is re-run (`recovered`), since nothing in the repository was wrong. An outage past a day
is filed as any other stale wait is (`fix_stall.STALL_AFTER`).

Stdlib plus this repo's modules. Tested in `tests/test_fix_waits.py`.
"""

from __future__ import annotations

import sys
import urllib.request
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fix_budget
import fix_findings
import fix_ledger
import fix_plan
import fix_reports

NO_ANSWER = "NO ANSWER"
TIMEOUT = 20
# Says what asks and nothing about whose machine it is.
USER_AGENT = "devkit-fix-pass"


def site_state(url: str, opener: Callable = urllib.request.urlopen) -> str:
    """`fix_budget.ANSWERS` when a GET of `url` succeeds with a body, else `NO_ANSWER`.

    The body is asked for because an empty 200 is how d2runewizard.com failed.
    """
    # `fix_reports.WAITS_LINE` admits https alone, so no `file:` URL reaches this.
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with opener(request, timeout=TIMEOUT) as response:
            body = response.read(4096)
    except (OSError, ValueError):  # URLError, HTTPError and a timeout are all OSError
        return NO_ANSWER
    return fix_budget.ANSWERS if body.strip() else NO_ANSWER


def state(url: str, pr_state: Callable[[str], str], opener: Callable | None = None) -> str:
    """The state of whatever `url` names: a PR's through `pr_state`, else the site's."""
    if fix_reports.PR_URL.fullmatch(url):
        return pr_state(url)
    return site_state(url, opener or urllib.request.urlopen)


def recovered(
    decision: fix_plan.Decision,
    ledger: dict[str, dict],
    escalated: fix_findings.Escalation,
    read: Callable[[str], str],
) -> fix_plan.Decision:
    """`decision`, or the `RERUN` that replaces it when the site its last fixer waited on
    answers again: the run that went red on the outage, its failed jobs run once more.

    Once per wait. A run still red after that is a failure the outage did not explain,
    and the next fixer's.
    """
    first = decision.failures[0]
    if decision.action != fix_plan.DISPATCH or not first.run_id or escalated.open:
        return decision
    url = fix_ledger.waiting_on(decision, ledger, fix_budget.since_for(decision, escalated))
    if not url or fix_reports.PR_URL.fullmatch(url):
        return decision
    note = f"{fix_plan.describe(first)}; {url} answers again: re-running its failed jobs"
    again = fix_plan.Decision(fix_plan.RERUN, note, (replace(first, lost_runs=(first.run_id,)),))
    waited, rerun = (fix_ledger.last_sent(each, ledger) for each in (decision, again))
    if rerun and fix_findings.after(waited, rerun):
        return decision
    return again if read(url) == fix_budget.ANSWERS else decision
