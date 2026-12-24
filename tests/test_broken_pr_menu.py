"""`scripts/broken_pr_menu.py`: what counts as broken, and the scan that finds it.

Split out of `tests/test_fix_prs.py` alongside the module itself, when `fix-prs.py`'s
`file_lines` was recorded a fifth time against the same never-cut seam. The division is
the one the two modules draw: everything here decides *what is red*, from the shapes
`gh` returns; everything left there *acts* -- reads one PR again, cuts the tree, opens
the session -- and the CLI tests stayed with it because the CLI did not move. The rows
a picker once drew from this scan are gone with the picker; `tests/test_fix_plan.py`
covers what replaced the ticking.

Every decision in the module is a pure function taking those shapes, so this suite
drives them directly and never a network. The two that spawn take a runner, and the
tests for them assert the argv rather than the effect.
"""

from __future__ import annotations

import datetime as _dt
import json
import subprocess

import pytest
from support import load_script

menu = load_script("scripts/broken_pr_menu.py")

NOW = _dt.datetime(2026, 9, 4, 12, 0, tzinfo=_dt.UTC)


def pr(**fields) -> dict:
    """An open, green, mergeable PR, overridden field by field."""
    base = {
        "number": 412,
        "title": "Teach the sweep about labels",
        "headRefName": "agent/sweep-labels-0904",
        "baseRefName": "main",
        "updatedAt": "2026-09-04T09:00:00Z",
        "url": "https://github.com/x/y/pull/412",
        "state": "OPEN",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "statusCheckRollup": [{"conclusion": "SUCCESS"}],
    }
    base.update(fields)
    return base


# --- what counts as broken --------------------------------------------------------


def test_a_green_mergeable_pr_is_not_broken():
    assert menu.broken_reason(pr()) == ""


def test_a_conflicting_pr_is_broken():
    assert menu.broken_reason(pr(mergeable="CONFLICTING")) == "merge conflict"


@pytest.mark.parametrize("mergeable", ["UNKNOWN", None, "CONFLICTING"])
@pytest.mark.parametrize("rollup", [[], [{"conclusion": "SUCCESS"}]])
def test_a_dirty_merge_is_broken_without_failed_checks(mergeable, rollup):
    entry = pr(mergeable=mergeable, mergeStateStatus="DIRTY", statusCheckRollup=rollup)
    assert menu.broken_reason(entry) == "merge conflict"


def test_nothing_about_a_merge_label_keeps_a_conflict_from_the_pass():
    """The drain skips a conflicted `merge-now` PR, so the resolver is all it has. Neither
    the scan nor the plan asks for labels: such a PR is broken like any other."""
    assert "labels" not in menu.PR_LIST_FIELDS.split(",")
    labelled = pr(mergeable="CONFLICTING", labels=[{"name": "merge-now"}])
    assert menu.broken_reason(labelled) == menu.broken_reason(pr(mergeable="CONFLICTING"))
    assert "merge conflict" in menu.broken_reason(labelled)


@pytest.mark.parametrize("state", ["UNKNOWN", "BLOCKED", "BEHIND", "UNSTABLE", "CLEAN", None])
def test_other_merge_states_are_not_conflicts(state):
    assert menu.broken_reason(pr(mergeable="UNKNOWN", mergeStateStatus=state)) == ""


def test_a_failed_check_run_is_broken():
    entry = pr(statusCheckRollup=[{"conclusion": "SUCCESS"}, {"conclusion": "FAILURE"}])
    assert menu.broken_reason(entry) == "1 check failing"


def test_a_failed_legacy_status_context_counts_too():
    """One rollup mixes both shapes, and only the check-run half carries `conclusion`."""
    entry = pr(statusCheckRollup=[{"state": "ERROR"}, {"state": "SUCCESS"}])
    assert menu.broken_reason(entry) == "1 check failing"


@pytest.mark.parametrize("mergeable", ["CONFLICTING", "UNKNOWN"])
def test_both_kinds_of_broken_are_reported_together(mergeable):
    entry = pr(
        mergeable=mergeable,
        mergeStateStatus="DIRTY",
        statusCheckRollup=[{"conclusion": "FAILURE"}, {"conclusion": "TIMED_OUT"}],
    )
    assert menu.broken_reason(entry) == "merge conflict + 2 checks failing"


def test_a_pending_gate_is_not_a_failure():
    """A run in flight is the normal state seconds after a push; a menu that called it
    broken would offer every PR on the machine."""
    assert menu.broken_reason(pr(statusCheckRollup=[{"conclusion": None}])) == ""


@pytest.mark.parametrize("conclusion", ["SKIPPED", "NEUTRAL", "SUCCESS"])
def test_a_check_that_did_not_apply_is_not_a_failure(conclusion):
    assert menu.broken_reason(pr(statusCheckRollup=[{"conclusion": conclusion}])) == ""


def test_unknown_mergeability_is_not_a_conflict():
    """GitHub reports UNKNOWN while the job is still running, which every fresh PR is."""
    assert menu.broken_reason(pr(mergeable="UNKNOWN")) == ""


def test_a_draft_is_never_broken_however_red_it_is():
    """A draft is not asking to be merged, so an agent sent at it has no finish line."""
    entry = pr(isDraft=True, mergeable="CONFLICTING", statusCheckRollup=[{"conclusion": "FAILURE"}])
    assert menu.broken_reason(entry) == ""


@pytest.mark.parametrize("rollup", [None, "FAILURE", 7, [None, "x", {"conclusion": 3}]])
def test_a_rollup_shape_this_does_not_know_counts_as_zero(rollup):
    """Total rather than raising: this decides whether a row appears in a dropdown, and a
    menu that could not be built is worse than a row that is merely wrong."""
    assert menu.failing_checks(rollup) == 0


def check(name: str, conclusion: str, started: str, workflow: str = "PR Gate") -> dict:
    return {
        "__typename": "CheckRun",
        "name": name,
        "workflowName": workflow,
        "conclusion": conclusion,
        "startedAt": started,
        "completedAt": started,
    }


def test_a_cancelled_run_superseded_by_a_green_one_is_not_failing():
    """devkit #888: a run cancelled by `cancel-in-progress` stays in the rollup beside the
    run that replaced it, and was sent to a fixer as "9 checks failing"."""
    rollup = [
        check("Lint", "CANCELLED", "2026-11-28T13:03:17Z"),
        check("Lint", "SUCCESS", "2026-11-28T13:03:19Z"),
        check("Tests", "SUCCESS", "2026-11-28T13:03:19Z"),
        check("Tests", "CANCELLED", "2026-11-28T13:03:18Z"),
    ]
    assert menu.failing_checks(rollup) == 0
    assert menu.broken_reason(pr(statusCheckRollup=rollup)) == ""


def test_the_newest_run_of_a_check_decides_even_when_it_is_red():
    rollup = [
        check("Lint", "SUCCESS", "2026-11-28T13:03:17Z"),
        check("Lint", "FAILURE", "2026-11-28T13:03:19Z"),
    ]
    assert menu.failing_checks(rollup) == 1


def test_the_same_job_name_in_two_workflows_is_two_checks():
    rollup = [
        check("Lint", "SUCCESS", "2026-11-28T13:03:19Z", workflow="PR Gate"),
        check("Lint", "FAILURE", "2026-11-28T13:03:17Z", workflow="Nightly"),
    ]
    assert menu.failing_checks(rollup) == 1


def test_current_checks_keeps_the_newest_run_and_every_unnamed_node():
    newer = check("Lint", "SUCCESS", "2026-11-28T13:03:19Z")
    legacy = {"state": "SUCCESS"}
    rollup = [check("Lint", "CANCELLED", "2026-11-28T13:03:17Z"), None, legacy, newer]
    assert menu.current_checks(rollup) == [legacy, newer]


@pytest.mark.parametrize("order", [1, -1])
def test_a_skipped_twin_never_hides_the_run_that_judged(order):
    """photolab #42: the gate's skipped twin started after the run whose Pre-commit gate
    failed, and the failure read as green."""
    failed = check("Pre-commit gate", "FAILURE", "2026-11-30T22:54:26Z")
    skipped = check("Pre-commit gate", "SKIPPED", "2026-11-30T22:54:31Z")
    assert menu.current_checks([failed, skipped][::order]) == [failed]
    assert menu.failing_checks([failed, skipped][::order]) == 1
    older_skip = check("E2E", "SKIPPED", "2026-11-30T22:54:20Z")
    newer_skip = check("E2E", "SKIPPED", "2026-11-30T22:54:31Z")
    assert menu.current_checks([older_skip, newer_skip]) == [newer_skip]


@pytest.mark.parametrize("order", [1, -1])
def test_a_cancelled_rerun_never_hides_the_run_that_judged(order):
    """2ba2874c: personal-website #22 passed, then a run at the same head started by a
    later event was cancelled by the merge, and the pass sent a fixer at "1 check failing"."""
    passed = check("Lint", "SUCCESS", "2026-12-03T01:30:03Z")
    cancelled = check("Lint", "CANCELLED", "2026-12-03T01:44:20Z")
    assert menu.current_checks([passed, cancelled][::order], failing=True) == [passed]
    assert menu.failing_checks([passed, cancelled][::order]) == 0
    failed = check("Lint", "FAILURE", "2026-12-03T01:30:03Z")
    assert menu.failing_checks([failed, cancelled][::order]) == 1


@pytest.mark.parametrize("order", [1, -1])
def test_asked_what_is_green_a_cancelled_newest_run_still_decides(order):
    """`adoption_prs._gate_green`: a newer run can be testing a moved base."""
    passed = check("Lint", "SUCCESS", "2026-12-03T01:30:03Z")
    cancelled = check("Lint", "CANCELLED", "2026-12-03T01:44:20Z")
    assert menu.current_checks([passed, cancelled][::order]) == [cancelled]


@pytest.mark.parametrize("failing", [False, True])
@pytest.mark.parametrize("order", [1, -1])
def test_a_check_cancelled_in_every_run_is_still_red_and_outranks_an_older_skip(order, failing):
    skipped = check("E2E", "SKIPPED", "2026-12-03T01:30:00Z")
    cancelled = check("E2E", "CANCELLED", "2026-12-03T01:30:13Z")
    assert menu.current_checks([cancelled, skipped][::order], failing) == [cancelled]
    assert menu.failing_checks([cancelled, skipped][::order]) == 1
    newer = check("E2E", "CANCELLED", "2026-12-03T01:44:20Z")
    assert menu.current_checks([cancelled, newer][::order], failing) == [newer]


@pytest.mark.parametrize("order", [1, -1])
def test_a_cancelled_run_a_newer_skip_replaced_is_not_failing(order):
    """0a43ee71: ibkr_trader #223's `pull_request` run was cancelled by a newer one that
    skipped every job, its dispatched gate passed, and the pass sent a fixer at "1 check
    failing" for the cancelled E2E. Asked what is green, the cancel still holds."""
    cancelled = check("E2E", "CANCELLED", "2026-12-03T04:18:30Z")
    skipped = check("E2E", "SKIPPED", "2026-12-03T04:18:40Z")
    assert menu.current_checks([cancelled, skipped][::order], failing=True) == [skipped]
    assert menu.failing_checks([cancelled, skipped][::order]) == 0
    assert menu.broken_reason(pr(statusCheckRollup=[cancelled, skipped][::order])) == ""
    assert menu.current_checks([cancelled, skipped][::order]) == [cancelled]
    failed = check("E2E", "FAILURE", "2026-12-03T04:18:20Z")
    assert menu.failing_checks([failed, cancelled, skipped][::order]) == 1


def in_run(node: dict, run_id: int) -> dict:
    url = f"https://github.com/o/r/actions/runs/{run_id}/job/{run_id}7"
    return {**node, "detailsUrl": url}


@pytest.mark.parametrize("order", [1, -1])
def test_asked_what_is_green_a_skip_in_a_run_that_passed_replaces_an_older_cancel(order):
    """d8f332ca: homelab #95's gate started twice. The cancelled run's E2E outranked the
    E2E the passing run skipped, so the PR read as not green to the pass."""
    twice = [
        in_run(check("Tests", "CANCELLED", "2026-12-23T16:57:00Z"), 1),
        in_run(check("E2E", "CANCELLED", "2026-12-23T16:57:02Z"), 1),
        in_run(check("Tests", "SUCCESS", "2026-12-23T16:57:09Z"), 2),
        in_run(check("E2E", "SKIPPED", "2026-12-23T16:57:15Z"), 2),
    ]
    found = menu.current_checks(twice[::order])
    assert {node["name"]: node["conclusion"] for node in found} == {
        "Tests": "SUCCESS",
        "E2E": "SKIPPED",
    }


@pytest.mark.parametrize("order", [1, -1])
def test_asked_what_is_green_a_run_that_only_skipped_replaces_no_cancel(order):
    """A twin whose every job skipped tested nothing, so the cancelled gate still holds;
    and a cancel newer than the skip was replaced by nothing."""
    cancelled = in_run(check("Tests", "CANCELLED", "2026-12-23T16:57:00Z"), 1)
    skipped = in_run(check("Tests", "SKIPPED", "2026-12-23T16:57:09Z"), 2)
    assert menu.current_checks([cancelled, skipped][::order]) == [cancelled]
    lint = in_run(check("Lint", "SUCCESS", "2026-12-23T16:57:09Z"), 2)
    late = in_run(check("Tests", "CANCELLED", "2026-12-23T16:58:00Z"), 3)
    assert late in menu.current_checks([late, skipped, lint][::order])


def test_unnamed_nodes_are_each_counted():
    rollup = [{"conclusion": "FAILURE"}, {"conclusion": "FAILURE"}, {"state": "ERROR"}]
    assert menu.failing_checks(rollup) == 3


# --- the source ------------------------------------------------------------------


def gh_returning(code: int, out: str):
    def gh_for(_path):
        def gh(*_args):
            return subprocess.CompletedProcess([], code, out, "")

        return gh

    return gh_for


def test_only_the_broken_ones_are_listed(monkeypatch, tmp_path):
    payload = json.dumps([pr(number=1), pr(number=2, mergeable="CONFLICTING")])
    monkeypatch.setattr(menu.sweep, "gh_for", gh_returning(0, payload))
    assert [entry["number"] for entry in menu.broken_prs(tmp_path)] == [2]


@pytest.mark.parametrize("mergeable", ["UNKNOWN", None])
@pytest.mark.parametrize(
    "fresh,reason,asks",
    [
        ({"mergeable": "CONFLICTING"}, "merge conflict", 1),
        ({"mergeable": "UNKNOWN", "mergeStateStatus": "DIRTY"}, "merge conflict", 1),
        ({"mergeable": "MERGEABLE"}, "", 1),
        # The answer that is not one. Asked again to the budget and then left as the list
        # had it, which reads as clean -- bounded, rather than a poll a person waits out.
        ({"mergeable": "UNKNOWN"}, "", menu.mergeability.ASKS),
        # Both of these settle the row on the first ask, so neither spends the budget:
        # a closed PR is one GitHub will never judge, and a draft is never a row.
        ({"mergeable": "CONFLICTING", "state": "CLOSED"}, "", 1),
        ({"mergeable": "CONFLICTING", "isDraft": True}, "", 1),
    ],
)
def test_the_scan_asks_again_about_a_verdict_that_has_not_arrived(
    monkeypatch, tmp_path, mergeable, fresh, reason, asks
):
    calls = []

    def gh(*args):
        calls.append(args[:3])
        asked = args[args.index("--json") + 1].split(",")
        entry = pr(mergeable=mergeable, statusCheckRollup=[])
        if args[1] == "view":
            entry.update(fresh)
        payload = {key: value for key, value in entry.items() if key in asked}
        return subprocess.CompletedProcess(
            [], 0, json.dumps([payload] if args[1] == "list" else payload), ""
        )

    monkeypatch.setattr(menu.sweep, "gh_for", lambda _path: gh)
    monkeypatch.setattr(menu.mergeability, "WAIT", 0)
    found = menu.broken_prs(tmp_path)
    assert calls == [("pr", "list", "--state"), *[("pr", "view", "412")] * asks]
    assert [menu.broken_reason(entry) for entry in found] == ([reason] if reason else [])
    if found:
        assert found[0]["updatedAt"] == pr()["updatedAt"]


def test_refresh_failure_keeps_known_check_failures(monkeypatch, tmp_path):
    entry = pr(mergeable="UNKNOWN", statusCheckRollup=[{"conclusion": "FAILURE"}])
    asked = []
    monkeypatch.setattr(menu.sweep, "gh_for", gh_returning(0, json.dumps([entry])))
    monkeypatch.setattr(menu, "pr_view", lambda *_args: asked.append(1) or {})
    monkeypatch.setattr(menu.mergeability, "WAIT", 0)
    assert menu.broken_prs(tmp_path) == [entry]
    # A view that answers nothing is indistinguishable from one that answers `UNKNOWN`,
    # so it costs the same budget and no more.
    assert len(asked) == menu.mergeability.ASKS


def test_settled_conflicts_and_drafts_need_no_refresh(monkeypatch, tmp_path):
    entries = [
        pr(mergeable="CONFLICTING", statusCheckRollup=[]),
        pr(isDraft=True, mergeable="UNKNOWN"),
    ]
    monkeypatch.setattr(menu.sweep, "gh_for", gh_returning(0, json.dumps(entries)))
    monkeypatch.setattr(menu, "pr_view", lambda *_args: pytest.fail("unnecessary refresh"))
    assert menu.broken_prs(tmp_path) == entries[:1]


# --- a gate the rollup cannot show ---------------------------------------------------


def unstable(**fields) -> dict:
    """carameli #527's shape: UNSTABLE, an empty rollup, a head a lock repair pushed."""
    shape = {
        "mergeStateStatus": "UNSTABLE",
        "statusCheckRollup": [],
        "headRefName": "dependabot/pip/x",
        "headRefOid": "9f379b2",
    }
    return pr(**{**shape, **fields})


class RunsGh:
    """A `gh` answering every call with `runs`, recording each argv in `calls`."""

    def __init__(self, runs: object, code: int = 0):
        self.runs, self.code = runs, code
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, *args: str) -> subprocess.CompletedProcess[str]:
        self.calls.append(args)
        return subprocess.CompletedProcess([], self.code, json.dumps(self.runs), "")


def runs_gh(runs: object, code: int = 0) -> RunsGh:
    return RunsGh(runs, code)


URL = "https://github.com/x/y/actions/runs/44749839977"


def test_a_failed_dispatched_gate_at_the_head_is_a_failing_check():
    gh = runs_gh(
        [
            {"headSha": "9f379b2", "conclusion": "failure", "url": URL},
            {"headSha": "4ebfa09", "conclusion": "success", "url": "u"},
        ]
    )
    node = menu.dispatched_gate(gh, unstable())
    assert node == {"name": "pr-gate.yml (dispatched)", "conclusion": "FAILURE", "detailsUrl": URL}
    asked = gh.calls[0]
    assert asked[:4] == ("run", "list", "--branch", "dependabot/pip/x")
    assert ("--event", "workflow_dispatch") == asked[6:8]
    assert ("--workflow", menu.GATE_WORKFLOW) == asked[4:6]


@pytest.mark.parametrize(
    "runs",
    [
        [{"headSha": "9f379b2", "conclusion": "success", "url": URL}],
        [{"headSha": "9f379b2", "conclusion": "", "url": URL}],  # still running
        [{"headSha": "older", "conclusion": "failure", "url": URL}],  # a superseded push
        [],
        "not a list",
    ],
)
def test_a_dispatched_gate_that_did_not_fail_at_the_head_adds_nothing(runs):
    assert menu.dispatched_gate(runs_gh(runs), unstable()) == {}


@pytest.mark.parametrize(
    "entry",
    [
        pr(mergeStateStatus="CLEAN", statusCheckRollup=[], headRefOid="9f379b2"),
        unstable(isDraft=True),
        unstable(headRefOid=""),
        pr(
            mergeStateStatus="UNSTABLE",
            headRefOid="9f379b2",
            statusCheckRollup=[{"conclusion": "FAILURE"}],
        ),
    ],
)
def test_only_an_unstable_pr_the_rollup_calls_clean_costs_a_call(entry):
    """A green PR, a draft, and one already red in its rollup need no second look."""
    assert menu.dispatched_gate(lambda *_a: pytest.fail("unnecessary call"), entry) == {}


def test_a_gh_that_cannot_list_runs_adds_nothing():
    assert menu.dispatched_gate(runs_gh([], code=1), unstable()) == {}

    def raising(*_args):
        raise OSError("no gh")

    assert menu.dispatched_gate(raising, unstable()) == {}


def test_the_scan_lists_a_pr_whose_only_red_is_a_dispatched_gate(monkeypatch, tmp_path):
    """The regression: carameli #527 was UNSTABLE with an empty rollup, so it was never
    broken here and the fix pass never sent anyone at it."""
    entry = unstable(mergeable="MERGEABLE")
    runs = [{"headSha": "9f379b2", "conclusion": "failure", "url": URL}]

    def gh(*args):
        payload = [entry] if args[:2] == ("pr", "list") else runs
        return subprocess.CompletedProcess([], 0, json.dumps(payload), "")

    monkeypatch.setattr(menu.sweep, "gh_for", lambda _path: gh)
    found = menu.broken_prs(tmp_path)
    assert [menu.broken_reason(row) for row in found] == ["1 check failing"]
    assert found[0]["statusCheckRollup"][-1]["detailsUrl"] == URL


def test_add_dispatched_gates_appends_to_the_rollup_it_finds(monkeypatch, tmp_path):
    """Appended, not replaced: `run_ids_from_rollup` reads the run id off the new node, and
    a rollup that was not a list is replaced by one holding just the node."""
    runs = [{"headSha": "9f379b2", "conclusion": "timed_out", "url": URL}]
    monkeypatch.setattr(menu.sweep, "gh_for", lambda _path: runs_gh(runs))
    kept = unstable(statusCheckRollup=[{"conclusion": "SUCCESS"}])
    odd = unstable(statusCheckRollup=None)
    green = pr()
    menu.add_dispatched_gates(tmp_path, [kept, odd, green])
    assert [n.get("conclusion") for n in kept["statusCheckRollup"]] == ["SUCCESS", "TIMED_OUT"]
    assert [n["detailsUrl"] for n in odd["statusCheckRollup"]] == [URL]
    assert green["statusCheckRollup"] == pr()["statusCheckRollup"]


@pytest.mark.parametrize("fields", [menu.PR_LIST_FIELDS, menu.PR_VIEW_FIELDS])
def test_both_queries_request_both_conflict_signals(fields):
    assert {"mergeable", "mergeStateStatus"} <= set(fields.split(","))


@pytest.mark.parametrize(
    "code,out", [(1, ""), (0, "not json"), (0, json.dumps({"message": "Bad credentials"}))]
)
def test_a_gh_failure_loses_the_rows_and_keeps_the_menu(monkeypatch, tmp_path, code, out):
    """An offline or unauthenticated machine must not fail the reconcile pass that calls
    this; it loses the rows, and the next pass writes them again."""
    monkeypatch.setattr(menu.sweep, "gh_for", gh_returning(code, out))
    assert menu.broken_prs(tmp_path) == []


def test_the_pr_is_re_read_live_rather_than_trusted_to_the_menu(monkeypatch, tmp_path):
    """The dropdown can be a quarter of an hour old, so what the agent is told about a PR
    comes from here and not from the row that was clicked."""
    monkeypatch.setattr(menu.sweep, "gh_for", gh_returning(0, json.dumps(pr(number=9))))
    assert menu.pr_view(tmp_path, 9)["number"] == 9


@pytest.mark.parametrize("code,out", [(1, ""), (0, "not json"), (0, "[]")])
def test_a_pr_view_that_cannot_be_read_is_empty_rather_than_a_traceback(
    monkeypatch, tmp_path, code, out
):
    """`[]` is in here because `gh` returning the wrong SHAPE must land in the same place
    as `gh` failing: `run_one` branches on emptiness, and a list would reach `.get`."""
    monkeypatch.setattr(menu.sweep, "gh_for", gh_returning(code, out))
    assert menu.pr_view(tmp_path, 9) == {}


def test_the_scan_covers_the_registry_not_just_the_stack_projects(monkeypatch, tmp_path):
    """And off the project registry, whatever is on disk under the root it is handed."""
    monkeypatch.setattr(menu.devkit_project, "known_projects", lambda: ["a", "b"])
    monkeypatch.setattr(menu, "broken_prs", lambda _dir: [])
    assert sorted(menu.scan(tmp_path / "missing")) == ["a", "b"]


def test_the_scan_asks_every_checkout_at_once_and_keeps_the_answers_paired(monkeypatch, tmp_path):
    """A person is waiting on this now, so the calls run concurrently -- and a pool hands
    results back in completion order, which would pair the wrong PRs with the wrong
    checkout if the mapping were built from that."""
    monkeypatch.setattr(menu.devkit_project, "known_projects", lambda: ["slow", "fast"])
    monkeypatch.setattr(
        menu,
        "broken_prs",
        lambda project_dir: [pr(number=1 if project_dir.name == "slow" else 2)],
    )
    found = menu.scan(tmp_path)
    assert found["slow"][0]["number"] == 1
    assert found["fast"][0]["number"] == 2


def test_an_empty_registry_scans_to_nothing_rather_than_an_empty_pool(tmp_path):
    """`ThreadPoolExecutor` refuses `max_workers=0`, so a root with no checkouts has to
    be answered before the pool is built."""
    assert menu.scan(tmp_path, projects=[]) == {}


def test_a_pick_is_a_checkout_and_a_number():
    assert menu.parse_pick("carameli:412") == menu.Pick("carameli", 412)


@pytest.mark.parametrize("token", ["carameli", "", ":412", "carameli:head", "none"])
def test_a_token_that_is_not_a_pick_is_refused(token):
    """A malformed pick is a typo in a hand-written argument; running the rest of the
    batch while dropping one is how a PR looks looked-at and was not. `none` is here
    because the sentinel row that once meant it is gone with the picker."""
    with pytest.raises(menu.FixError):
        menu.parse_pick(token)


def test_the_scan_settles_with_this_checkouts_own_gh(monkeypatch, tmp_path):
    """`pr_mergeability` owns the asking and is tested on its own; what is left here is
    the binding -- that `settle_mergeability` hands it this checkout's `gh pr view`."""
    asked = []
    monkeypatch.setattr(
        menu, "pr_view", lambda directory, number: asked.append((directory, number)) or {}
    )
    monkeypatch.setattr(menu.mergeability, "WAIT", 0)
    menu.settle_mergeability(tmp_path, [pr(mergeable="UNKNOWN")])
    assert asked == [(tmp_path, 412)] * menu.mergeability.ASKS


def test_ticked_rows_split_on_the_space_and_de_duplicate():
    assert menu.split_picks("a:1 b:2 a:1") == ["a:1", "b:2"]


def test_nothing_ticked_splits_to_nothing():
    assert menu.split_picks("") == []
