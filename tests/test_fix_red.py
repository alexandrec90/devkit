"""`scripts/fix_red.py`: step 3 of the fix pass -- what is red, and re-running a gate."""

from __future__ import annotations

import dataclasses
import datetime as _dt
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import fix_cycle
import fix_findings
import fix_loop
import fix_plan
import fix_red


def _regate_world(monkeypatch, code: int, err: str = "", answers: list | None = None) -> list:
    """`answers`, when given, is `(code, err)` per call in turn; else every call is `code`."""
    asked: list = []

    def gh(*args):
        asked.append(args)
        answer = answers.pop(0) if answers else (code, err)
        return subprocess.CompletedProcess(args, answer[0], "", answer[1])

    monkeypatch.setattr(fix_red.sweep, "gh_for", lambda _p: gh)
    monkeypatch.setattr(fix_red.time, "sleep", lambda _s: None)
    monkeypatch.setattr(fix_red.sweep, "git_for", lambda _p: lambda *a: None)
    monkeypatch.setattr(fix_red.tb, "detect_default_branch", lambda _git, fallback="main": "master")
    return asked


def _e2e_devkit(tmp_path: Path, hosts=None) -> Path:
    """The devkit checkout under `tmp_path`, assigning `hosts` in its `projects.toml`."""
    root = tmp_path / "devkit"
    root.mkdir(exist_ok=True)
    if hosts is not None:
        if isinstance(hosts, str):
            value = json.dumps(hosts)
        else:
            value = (
                "{"
                + ", ".join(f"{json.dumps(k)} = {json.dumps(v)}" for k, v in hosts.items())
                + "}"
            )
        (root / "projects.toml").write_text(
            f'[settings."devkit.localE2e"]\nhosts = {value}\n', encoding="utf-8"
        )
    return root


def test_a_project_another_machine_tests_has_no_local_result_here(tmp_path):
    """This machine's results from before the run moved are never replaced, and held six
    projects for two weeks behind a re-test due nowhere (DESKTOP-ML5F3PJ, 2026-11-21)."""
    root = _e2e_devkit(tmp_path, {"*": "desktop-a", "carameli": "desktop-b"})
    assert fix_red.e2e_here(["carameli", "devkit"], "desktop-b", root) == ["carameli"]
    assert fix_red.e2e_here(["carameli", "devkit"], "desktop-c", root) == []


def test_with_no_assignment_or_no_registry_every_project_is_read_here(tmp_path):
    projects = ["carameli", "devkit"]
    assert fix_red.e2e_here(projects, "desktop-a", _e2e_devkit(tmp_path)) == projects
    assert fix_red.e2e_here(projects, "desktop-a", tmp_path / "x") == projects


def test_the_assignment_is_read_from_projects_toml(tmp_path):
    root = _e2e_devkit(tmp_path)
    assert fix_red.e2e_here(["carameli"], "desktop-b", root) == ["carameli"]
    (root / "projects.toml").write_text(
        '[settings."devkit.localE2e"]\nhosts = "desktop-b"\n', encoding="utf-8"
    )
    assert fix_red.e2e_here(["carameli"], "desktop-c", root) == []


def test_collect_red_reads_only_this_machines_heavy_tier_and_every_medium_one(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(fix_red, "REPO_ROOT", tmp_path / "devkit")
    _e2e_devkit(tmp_path, "desktop-a")
    monkeypatch.setattr(fix_red.rc_config.harness_events, "host_name", lambda: "desktop-b")
    monkeypatch.setattr(fix_red.menu, "scan", lambda *_a: [])
    monkeypatch.setattr(fix_red.gate_evidence, "collect_default_branches", lambda *_a: {})
    monkeypatch.setattr(fix_red.gate_evidence, "collect", lambda *_a: [])
    asked: dict = {}

    def collect(_root, projects, _git_for, tier=fix_red.e2e_results.E2E):
        asked[tier.workflow] = list(projects)
        return []

    def deploys(_root, projects, _git_for):
        asked[fix_red.fix_plan.DEPLOY] = list(projects)
        return []

    monkeypatch.setattr(fix_red.e2e_results, "collect", collect)
    monkeypatch.setattr(fix_red.deploy_merged, "collect", deploys)
    fix_red.collect_red(tmp_path, ["carameli"], [])
    assert asked == {
        fix_red.e2e_results.E2E.workflow: [],
        fix_red.e2e_results.MEDIUM.workflow: ["carameli"],
        # Read where the heavy tier is, since it runs in that tier's job: so are the
        # health check and the deploy.
        fix_red.e2e_results.HEALTH.workflow: [],
        fix_red.fix_plan.DEPLOY: [],
    }


def test_collect_red_marks_a_health_red_whose_deploy_failed_here(monkeypatch, tmp_path):
    """ea818e7b: a health fixer was sent at an install older than the merged fix."""
    monkeypatch.setattr(fix_red.menu, "scan", lambda *_a: [])
    monkeypatch.setattr(fix_red.gate_evidence, "collect_default_branches", lambda *_a: {})
    monkeypatch.setattr(fix_red.gate_evidence, "collect", lambda *_a: [])
    monkeypatch.setattr(fix_red, "e2e_here", list)
    health = fix_red.e2e_results.HEALTH
    red = fix_red.fix_plan.Failure(
        fix_red.fix_plan.LOCAL, "carameli", 0, "t", "", workflow=health.workflow
    )

    def collect(_root, _projects, _git_for, tier=fix_red.e2e_results.E2E):
        return [red] if tier is health else []

    monkeypatch.setattr(fix_red.e2e_results, "collect", collect)
    dm = fix_red.deploy_merged
    monkeypatch.setattr(dm, "collect", lambda *_a: [])
    failed = dm.Deployed("carameli", "abc123", dm.FAILED, "t", "exit 1")
    dm.write(failed, "", tmp_path / fix_red.fix_cycle.DEVKIT)
    failures, _green, _unread = fix_red.collect_red(tmp_path, ["carameli"], [])
    assert [f.deploy_failed for f in failures] == ["abc123"]


def _health_red(devkit: Path, output: str = "FAILED health::check::data-lake::rows"):
    results = fix_red.e2e_results
    red = results.Result(
        "data-lake", results.FAILED, "dd051c5", "main", signature=("health::check::rows",)
    )
    results.record(red, output, devkit, results.HEALTH)
    failure = results.to_failure(red, "dd051c5", devkit, results.HEALTH)
    assert failure is not None
    return red, failure


def test_a_reds_evidence_outlives_the_run_that_replaces_it(tmp_path):
    """e5ef0f09: the fixer's `output.log` was the empty one of a pass made since."""
    results = fix_red.e2e_results
    red, failure = _health_red(tmp_path / "devkit")
    [kept] = fix_red.keep_evidence([failure], tmp_path / ".evidence")
    green = dataclasses.replace(red, status=results.PASSED, signature=())
    results.record(green, "", tmp_path / "devkit", results.HEALTH)
    placed = fix_red.gate_evidence.place(kept, tmp_path / "tree")
    assert placed is not None
    assert (placed / results.OUTPUT_FILE).read_text(encoding="utf-8").startswith("FAILED health")


def test_a_red_replaced_by_a_pass_before_its_evidence_was_kept_is_dropped(tmp_path):
    results = fix_red.e2e_results
    red, failure = _health_red(tmp_path / "devkit")
    results.record(
        dataclasses.replace(red, status=results.PASSED), "", tmp_path / "devkit", results.HEALTH
    )
    assert fix_red.keep_evidence([failure], tmp_path / ".evidence") == []


def test_evidence_that_is_not_a_local_runs_or_cannot_be_copied_is_left_as_it_is(tmp_path):
    _, failure = _health_red(tmp_path / "devkit")
    gone = dataclasses.replace(failure, evidence=str(tmp_path / "nowhere"))
    bare = dataclasses.replace(failure, evidence="")
    gate = dataclasses.replace(failure, kind=fix_plan.BRANCH)
    failures = [gone, bare, gate]
    assert fix_red.keep_evidence(failures, tmp_path / ".evidence") == failures


def test_an_older_reds_evidence_is_not_mixed_into_the_next_ones(tmp_path):
    _, failure = _health_red(tmp_path / "devkit")
    old = tmp_path / ".evidence" / "data-lake-runtime-health-main"
    old.mkdir(parents=True)
    (old / "runtime-health.json").write_text("{}", encoding="utf-8")
    [kept] = fix_red.keep_evidence([failure], tmp_path / ".evidence")
    assert Path(kept.evidence) == old
    assert not (old / "runtime-health.json").exists()


def test_regate_dispatches_the_gate_on_the_default_branch(monkeypatch, tmp_path):
    """devkit main at a merge the auto-merge workflow made: `GITHUB_TOKEN` raises no push
    event, so no gate ran at the tip and every pass held every project PR behind it."""
    asked = _regate_world(monkeypatch, 0)
    ok, line = fix_red.regate(tmp_path)
    assert ok and line.startswith("master -- ")
    assert asked == [("workflow", "run", fix_red.gate_evidence.GATE_WORKFLOW, "--ref", "master")]


def test_a_regate_gh_refuses_is_said_with_its_last_line(monkeypatch, tmp_path):
    _regate_world(monkeypatch, 1, "warn\nHTTP 422: Workflow does not have 'workflow_dispatch'\n")
    ok, line = fix_red.regate(tmp_path)
    assert not ok and line.endswith("HTTP 422: Workflow does not have 'workflow_dispatch'")


def test_a_regate_gh_fails_silently_on_is_retried(monkeypatch, tmp_path):
    """285c2b45 and five more, 2026-12-12: `gh` exited non-zero with both streams empty,
    each row read `FAILED to re-run the gate: ?`, and the same dispatch went through when
    run again."""
    asked = _regate_world(monkeypatch, 0, answers=[(1, ""), (0, "")])
    ok, line = fix_red.regate(tmp_path)
    assert ok and line == "master -- no verdict at the tip; gate re-run"
    assert len(asked) == 2


def test_a_regate_gh_never_answers_is_filed_with_its_exit_code(monkeypatch, tmp_path):
    asked = _regate_world(monkeypatch, 3221225794)
    ok, line = fix_red.regate(tmp_path)
    tries = len(fix_red.REGATE_RETRY_SECONDS) + 1
    assert not ok and len(asked) == tries
    assert line == (
        f"master -- FAILED to re-run the gate: gh said nothing (exit 3221225794) on all {tries} tries"
    )
    assert "?" not in line


_GATEWAY = "HTTP 504: We couldn't respond to your request in time. Sorry about that. (https://api.github.com/x)"


def test_a_regate_github_times_out_on_is_retried(monkeypatch, tmp_path):
    """bc1ec6d1: one `HTTP 504` from the dispatch API was filed as a harness defect, and a
    fixer sent at devkit for a GitHub hiccup the next attempt would have cleared."""
    asked = _regate_world(monkeypatch, 0, answers=[(1, _GATEWAY), (0, "")])
    ok, line = fix_red.regate(tmp_path)
    assert ok and line == "master -- no verdict at the tip; gate re-run"
    assert len(asked) == 2


def test_a_regate_github_keeps_failing_on_is_deferred_not_filed(monkeypatch, tmp_path):
    """Still a server error after every retry: the next pass re-runs it, since the tip is
    still unread, so the line carries no `FAILED` for `fix-pass.py` to file."""
    slept: list = []
    asked = _regate_world(monkeypatch, 1, _GATEWAY)
    monkeypatch.setattr(fix_red.time, "sleep", slept.append)
    ok, line = fix_red.regate(tmp_path)
    assert not ok and "FAILED" not in line
    assert line.startswith("master -- gate re-run deferred: GitHub answered HTTP 504")
    assert len(asked) == len(fix_red.REGATE_RETRY_SECONDS) + 1
    assert slept == list(fix_red.REGATE_RETRY_SECONDS)


def test_a_refusal_is_not_retried(monkeypatch, tmp_path):
    asked = _regate_world(monkeypatch, 1, "HTTP 422: Workflow does not have 'workflow_dispatch'")
    ok, line = fix_red.regate(tmp_path)
    assert not ok and "FAILED" in line
    assert len(asked) == 1


_NO_WORKFLOW = (
    "HTTP 404: workflow pr-gate.yml not found on the default branch "
    "(https://api.github.com/repos/o/skinamp/actions/workflows/pr-gate.yml)"
)


def _seed_world(monkeypatch, *, empty: str, local: int = 0, pushed: tuple = (0, "")) -> dict:
    """skinamp, 2026-11-02 (3120f1ce): `gh repo create --push` made the repo, and the run
    was ended before its push, so GitHub holds no branch and the dispatch 404s."""
    seen: dict = {"gh": [], "git": []}

    def gh(*args):
        seen["gh"].append(args)
        if args[:2] == ("repo", "view"):
            return subprocess.CompletedProcess(args, 0, f"{empty}\n", "")
        return subprocess.CompletedProcess(args, 1, "", _NO_WORKFLOW)

    def git(*args, env=None):
        seen["git"].append((args, env))
        if args[0] == "rev-parse":
            return subprocess.CompletedProcess(args, local, "", "")
        return subprocess.CompletedProcess(args, pushed[0], "", pushed[1])

    monkeypatch.setattr(fix_red.sweep, "gh_for", lambda _p: gh)
    monkeypatch.setattr(fix_red.sweep, "git_for", lambda _p: git)
    monkeypatch.setattr(fix_red.time, "sleep", lambda _s: None)
    monkeypatch.setattr(fix_red.tb, "detect_default_branch", lambda _git, fallback="main": "main")
    return seen


def test_a_repo_github_holds_no_branch_of_is_seeded_with_the_local_default(monkeypatch, tmp_path):
    seen = _seed_world(monkeypatch, empty="true")
    ok, line = fix_red.regate(tmp_path)
    assert ok, line
    assert "FAILED" not in line and "pushed main" in line
    (push, env) = seen["git"][-1]
    assert push == ("push", "-u", "origin", "main")
    # The generator's own waiver, and the pass's push-gate skip: CI gates the push.
    assert env["DEVKIT_SKIP_BRANCH_POLICY"] == "1"
    assert fix_red.SKIP_PUSH_GATE in env["SKIP"].split(",")


def test_a_404_on_a_repo_with_branches_is_never_seeded(monkeypatch, tmp_path):
    """A repo whose default branch lacks the workflow is a real defect, and a push there
    could land local commits nobody reviewed on a published main."""
    seen = _seed_world(monkeypatch, empty="false")
    ok, line = fix_red.regate(tmp_path)
    assert not ok and line.startswith("main -- FAILED to re-run the gate: HTTP 404")
    assert not [args for args, _ in seen["git"] if args[0] == "push"]


def test_a_seed_with_nothing_local_or_a_refused_push_is_filed(monkeypatch, tmp_path):
    _seed_world(monkeypatch, empty="true", local=1)
    ok, line = fix_red.regate(tmp_path)
    assert not ok and line == "main -- FAILED to seed the empty GitHub repo: no local main"
    _seed_world(monkeypatch, empty="true", pushed=(1, "x\n! [remote rejected] main -> main\n"))
    ok, line = fix_red.regate(tmp_path)
    assert not ok
    assert line == "main -- FAILED to seed the empty GitHub repo: ! [remote rejected] main -> main"


def test_seed_env_adds_to_a_skip_list_already_set(monkeypatch):
    monkeypatch.setenv("SKIP", "ruff")
    assert fix_red.seed_env()["SKIP"] == f"ruff,{fix_red.SKIP_PUSH_GATE}"


def test_the_seed_skips_the_push_gate_the_shipper_skips():
    import ship_intent

    assert fix_red.SKIP_PUSH_GATE == ship_intent.SKIP_PUSH_GATE


@pytest.mark.parametrize(
    ("code", "out", "empty"),
    [(0, "true\n", True), (0, "false\n", False), (1, "", False), (0, "", False)],
)
def test_unseeded_is_true_only_when_github_says_the_repo_is_empty(code, out, empty):
    """A `gh` that failed says nothing about the repo, so it never reads as empty: a seed
    pushes a default branch, and only an answer of `true` makes that safe."""
    asked: list = []

    def gh(*args):
        asked.append(args)
        return subprocess.CompletedProcess(args, code, out, "")

    assert fix_red.unseeded(gh) is empty
    assert asked == [("repo", "view", "--json", "isEmpty", "--jq", ".isEmpty")]


def test_seed_pushes_the_local_default_branch_and_says_so():
    calls: list = []

    def git(*args, env=None):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    assert fix_red.seed(git, "main") == (
        True,
        "main -- GitHub held no branch; pushed main, which raises its gate",
    )
    assert calls == [
        ("rev-parse", "--verify", "--quiet", "refs/heads/main"),
        ("push", "-u", "origin", "main"),
    ]


@pytest.mark.parametrize(
    ("said", "transient"),
    [
        (_GATEWAY, True),
        ("HTTP 502: Bad Gateway", True),
        ("HTTP 503: No server is currently available", True),
        ('Post "https://api.github.com/x": net/http: TLS handshake timeout', True),
        ("error connecting to api.github.com", True),
        # 4d942641: how a push words GitHub's 500.
        ("remote: Internal Server Error", True),
        ("fatal: unable to access 'https://github.com/o/r.git/': Could not resolve host", True),
        ("! [remote rejected] main -> main (protected branch hook declined)", False),
        ("HTTP 422: Workflow does not have 'workflow_dispatch'", False),
        ("HTTP 404: Not Found", False),
        ("HTTP 5000 widgets", False),
        ("", False),
    ],
)
def test_transient_names_only_a_server_or_network_failure(said, transient):
    assert fix_red.transient(said) is transient


def test_regate_unread_re_runs_each_and_reports_only_the_dispatched(monkeypatch, tmp_path):
    answers = {"devkit": (True, "main -- gate re-run"), "carameli": (False, "main -- FAILED x")}
    monkeypatch.setattr(fix_red, "regate", lambda project_dir: answers[project_dir.name])
    lines, rerun = fix_red.regate_unread(tmp_path, ["devkit", "carameli"], fix_cycle.DISPATCH)
    assert lines == ["devkit main -- gate re-run", "carameli main -- FAILED x"]
    assert rerun == {"devkit"}


def test_regate_unread_outside_dispatch_only_says_what_it_would_do(monkeypatch, tmp_path):
    monkeypatch.setattr(fix_red, "regate", lambda _d: pytest.fail("plan re-gated"))
    lines, rerun = fix_red.regate_unread(tmp_path, ["devkit"], fix_cycle.PLAN)
    assert lines == ["devkit -- would re-run the gate: no verdict at the tip"]
    # Counted as re-run all the same: a rehearsal that held every project fixer behind
    # "devkit's gate could not be read" showed holds the dispatch pass never makes.
    assert rerun == {"devkit"}
    assert fix_red.regate_unread(tmp_path, [], fix_cycle.DISPATCH) == ([], set())


# --- a gate GitHub refused to start over billing -------------------------------------

BILLED = (f"Lint / {fix_plan.NO_BILLING}",)


def _billing_ctx(tmp_path: Path, mode: str = fix_cycle.DISPATCH) -> fix_loop.Context:
    devkit = tmp_path / "devkit"
    devkit.mkdir(exist_ok=True)
    now = _dt.datetime(2026, 10, 29, 23, 0, tzinfo=_dt.UTC)
    return fix_loop.Context(tmp_path, [], devkit, tmp_path / "l.json", tmp_path / "h", mode, now)


def _skipped(signature: tuple[str, ...], project: str = "productivity-tracker"):
    failure = fix_plan.Failure(
        kind=fix_plan.PR,
        project=project,
        number=3,
        title="T",
        url=f"u/{project}",
        signature=signature,
    )
    return fix_plan.Decision(fix_plan.SKIP, "n", (failure,))


def test_a_gate_refused_over_billing_files_one_finding_awaiting_a_person(tmp_path):
    """productivity-tracker #3, social-scraper #108: the plan's skip line alone is a
    record line a person has to notice; the finding puts the step on the dashboard."""
    ctx = _billing_ctx(tmp_path)
    journal = fix_findings.Journal(ctx.devkit_dir)
    skipped = [_skipped(BILLED), _skipped(BILLED, "social-scraper"), _skipped(("x::y",))]
    assert fix_red.billing(ctx, journal, skipped) == []
    [found] = journal.findings
    assert (found.kind, found.project, found.evidence) == (
        fix_red.BILLING_KIND,
        "devkit",
        "u/productivity-tracker",
    )
    assert found.detail == fix_red.BILLING_DETAIL
    fix_loop.record(ctx, journal)
    items = fix_findings.triage.open_items(fix_findings.triage.load(ctx.devkit_dir))
    assert list(fix_findings.triage.awaiting_person(items).values()) == [fix_plan.BILLING_STEP]


def test_a_pass_with_no_billing_refusal_retires_the_open_finding(tmp_path):
    """Nothing else would: the person who settled the bill rarely writes the resolution."""
    ctx = _billing_ctx(tmp_path)
    journal = fix_findings.Journal(ctx.devkit_dir)
    fix_red.billing(ctx, journal, [_skipped(BILLED)])
    fix_loop.record(ctx, journal)
    [item] = fix_findings.triage.open_items(fix_findings.triage.load(ctx.devkit_dir))
    crashed = fix_findings.Journal(ctx.devkit_dir, crashed=["collect"])
    assert fix_red.billing(ctx, crashed, []) == [], "a pass that read no gate proves nothing"
    rehearsal = _billing_ctx(tmp_path, fix_cycle.PLAN)
    assert fix_red.billing(rehearsal, journal, [])[0].startswith(f"would retire [{item.id}]")
    assert fix_findings.triage.open_items(fix_findings.triage.load(ctx.devkit_dir)) != []
    [line] = fix_red.billing(ctx, journal, [_skipped(("x::y",))])
    assert line == f"retired [{item.id}] -- no gate was refused over billing on this pass"
    assert fix_findings.triage.open_items(fix_findings.triage.load(ctx.devkit_dir)) == []
    assert fix_red.billing(ctx, journal, []) == []


def test_a_stall_filed_over_a_billing_skip_is_retired_while_the_refusal_lasts(tmp_path):
    """Five such stalls were open on 2026-11-01, each one more tray row for the account
    finding's step; `fix_stall` files no new one, and these go on the next pass."""
    ctx = _billing_ctx(tmp_path)
    journal = fix_findings.Journal(ctx.devkit_dir)
    stall = (
        f"skipped since 2026-10-30T00:00: productivity-tracker #3 -- Lint / {fix_plan.NO_BILLING}"
    )
    journal.add(
        fix_findings.Finding("stalled", "productivity-tracker", stall),
        fix_findings.Finding("stalled", "carameli", "waiting since x: carameli #8 -- held"),
    )
    fix_loop.record(ctx, journal)
    items = fix_findings.triage.open_items(fix_findings.triage.load(ctx.devkit_dir))
    [billed] = [item for item in items if fix_plan.NO_BILLING in item.fields["detail"]]
    rehearsal = _billing_ctx(tmp_path, fix_cycle.PLAN)
    assert fix_red.billing(rehearsal, fix_findings.Journal(ctx.devkit_dir), [_skipped(BILLED)]) == [
        f"would retire [{billed.id}] -- the account's actions-billing-refused finding names this"
    ]
    fresh = fix_findings.Journal(ctx.devkit_dir)
    [line] = fix_red.billing(ctx, fresh, [_skipped(BILLED)])
    assert line.startswith(f"retired [{billed.id}]")
    assert [f.kind for f in fresh.findings] == [fix_red.BILLING_KIND]
    [left] = fix_findings.triage.open_items(fix_findings.triage.load(ctx.devkit_dir))
    assert "carameli #8" in left.fields["detail"], "a stall about anything else is kept"


def _red(project: str, workflow: str) -> fix_plan.Failure:
    return fix_plan.Failure(
        kind=fix_plan.LOCAL, project=project, number=0, title="T", url="u", workflow=workflow
    )


def test_retest_held_marks_only_the_medium_tier_reds_the_disk_floor_holds():
    """52d87dcd: devkit's medium-tier red was held for a re-test the disk floor kept from
    coming, and its hold said nothing of the disk."""
    reds = [
        _red("devkit", fix_plan.MEDIUM_TIER),
        _red("tvshell", fix_plan.MEDIUM_TIER),
        _red("devkit", fix_plan.RUNTIME_HEALTH),
    ]
    marked = fix_red.retest_held(reds, ["devkit"])
    assert [f.retest_held for f in marked] == [fix_plan.RETEST_HELD_FOR_DISK, "", ""]
    assert fix_red.retest_held(reds, []) == reds


def _came_back(**fields) -> fix_plan.Failure:
    """A medium tier red seen at `a`, again at `b`, with the tip at `c` by now."""
    red = _red("devkit", fix_plan.MEDIUM_TIER)
    base: dict[str, Any] = {
        "base": "main",
        "sha": "b" * 12,
        "tip": "c" * 12,
        "first_seen": "a" * 12,
    }
    return dataclasses.replace(red, signature=("exited 124",), **(base | fields))


def _planned(failure: fix_plan.Failure, ledger: Path) -> str:
    [marked] = fix_red.mark_unsent([failure], ledger)
    [decision] = fix_plan.plan([marked], "v0-11-23", {"v0-11-23": ()})
    return decision.action


def test_a_medium_red_that_came_back_with_nobody_sent_is_sent_not_held(tmp_path):
    """2026-12-18: devkit's tier was red five runs in a row, and each was already behind
    the tip when the pass read it, so every pass held it for the next run."""
    ledger = tmp_path / "dispatch.json"
    assert _planned(_came_back(), ledger) == fix_plan.DISPATCH
    assert _planned(_came_back(first_seen=""), ledger) == fix_plan.HOLD, "its re-test is to come"


@pytest.mark.parametrize("grouped", [False, True])
def test_a_medium_red_a_session_was_sent_at_is_held_for_the_re_test(tmp_path, grouped):
    """What moved the tip may be that session's own merged fix."""
    ledger = tmp_path / "dispatch.json"
    others = (_red("tvshell", fix_plan.MEDIUM_TIER),) if grouped else ()
    action = fix_plan.UPSTREAM if grouped else fix_plan.DISPATCH
    sent = fix_plan.Decision(action, "n", (_came_back(), *others))
    fix_red.fix_ledger.record_sent(ledger, sent)
    assert _planned(_came_back(sha="d" * 12), ledger) == fix_plan.HOLD
    key = fix_red.fix_ledger.decision_key(sent)
    fix_red.fix_ledger.mark_dead(ledger, key, "it never started")
    assert _planned(_came_back(), ledger) == fix_plan.DISPATCH, "a dead session fixed nothing"


def test_a_red_that_came_back_is_still_held_while_the_disk_floor_holds_the_tier(tmp_path):
    held = _came_back(retest_held=fix_plan.RETEST_HELD_FOR_DISK)
    assert _planned(held, tmp_path / "dispatch.json") == fix_plan.HOLD


def test_a_disk_hold_only_a_person_can_free_names_their_step(tmp_path):
    """9905d1cc: with the reclaim saying Windows update staging filled the drive, the hold
    still read as a stall and was filed 14 times, a fixer sent at each."""
    reds = [_red("devkit", fix_plan.MEDIUM_TIER), _red("tvshell", fix_plan.MEDIUM_TIER)]
    marked = fix_red.retest_held(reds, ["devkit"], staged=True)
    assert [f.retest_held for f in marked] == [fix_red.RETEST_HELD_FOR_PERSON, ""]
    assert fix_findings.triage.PERSON_STEP in fix_red.RETEST_HELD_FOR_PERSON
    assert fix_red.STAGING_STEP in fix_red.RETEST_HELD_FOR_PERSON
    assert not any(ch.isdigit() for ch in fix_red.RETEST_HELD_FOR_PERSON), "a stable ledger key"


def test_staging_left_reads_the_last_reclaim(tmp_path):
    assert not fix_red.staging_left(tmp_path), "no reclaim has run"
    artifact = tmp_path / fix_red.RECLAIM_ARTIFACT
    artifact.parent.mkdir(parents=True)
    artifact.write_text("  free disk   7.8 -> 7.8 GB\n", encoding="utf-8")
    assert not fix_red.staging_left(tmp_path)
    artifact.write_text(f"  {fix_red.STAGING_SAID} -- real GB\n", encoding="utf-8")
    assert fix_red.staging_left(tmp_path)
