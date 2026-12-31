"""Tests for the cross-project ship sweep.

The two contract tests at the bottom (`test_classify_is_total`,
`test_every_actionable_verdict_has_a_plan`) are the ones that matter: together
they are the machine-checkable form of "nothing gets stranded". Everything above
them pins the individual decisions.
"""

import datetime as dt
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest
from support import refuses_retired_flag, sweep

import devkit_manifest

# Pinned so branch names are assertable: tb.branch_name() stamps -<mmdd>.
DATE = dt.date(2026, 7, 29)

State = sweep.State
classify = sweep.classify
plan_for = sweep.plan_for


def on_default(**overrides) -> State:
    """A checkout sitting on its default branch."""
    base = {"name": "proj", "default_branch": "main", "branch": "main", "host": "github"}
    return State(**{**base, **overrides})


def on_feature(**overrides) -> State:
    """A checkout on a task branch, one commit ahead, pushed."""
    base = {
        "name": "proj",
        "default_branch": "main",
        "branch": "claude/thing-0727",
        "host": "github",
        "ahead": 1,
        "upstream": "origin/claude/thing-0727",
        "unpushed": 0,
    }
    return State(**{**base, **overrides})


def on_anchor(**overrides) -> State:
    """A linked worktree on its long-lived anchor branch (the `carameli-b` case)."""
    base = {
        "name": "proj-b",
        "default_branch": "main",
        "branch": "proj-b",
        "host": "github",
        "linked": True,
        "local_branches": ("main", "proj-b"),
    }
    return State(**{**base, **overrides})


# --- which registered checkouts the sweep manages -----------------------------------

REGISTRY = ["carameli", "carameli-b", "ibkr_trader", "devkit", "reference-checkout"]


def test_managed_keeps_the_registry_order():
    assert sweep.managed(REGISTRY, frozenset()) == REGISTRY


def test_excluded_checkouts_are_dropped():
    """`DEFAULT_EXCLUDE` is empty today, so the default drops nothing and this would
    pass vacuously read against it. The exclusion is passed in explicitly instead --
    which is the mechanism, and the thing that has to still work when a reference
    checkout is registered again."""
    excluded = frozenset({"reference-checkout"})
    assert "reference-checkout" not in sweep.managed(REGISTRY, excluded)
    assert len(sweep.managed(REGISTRY, excluded)) == 4
    # And the default: nothing is excluded unless a caller says so.
    assert len(sweep.managed(REGISTRY)) == 5


def test_the_workspace_file_parser_is_gone():
    """The registry is `projects.toml`; nothing reads a workspace file's `folders`."""
    assert not hasattr(sweep, "parse_workspace")


def test_held_reads_a_stored_value_and_is_empty_for_any_other_shape():
    """An absent or misshapen setting is "nothing on hold", never an error: the pass
    that reads it runs unattended and must not stop over a config it does not need."""
    assert sweep.ON_HOLD_SETTING == "devkit.onHold"
    assert sweep.held(["a", "", 3]) == frozenset({"a"})
    assert sweep.held("a") == sweep.held(None) == sweep.held({"a": 1}) == frozenset()


# --- main: the checkouts come off the registry --------------------------------------


def _no_git(monkeypatch):
    """Every checkout inspected as a directory that is not a repository."""
    monkeypatch.setattr(
        sweep,
        "sweep",
        lambda root, names, fetch=True: [
            sweep.Result(sweep.State(name=name), sweep.SKIPPED, "not a git checkout", [])
            for name in names
        ],
    )


def test_main_sweeps_the_registry_under_the_root_with_no_workspace_file(
    tmp_path, monkeypatch, capsys
):
    seen = {}
    monkeypatch.setattr(sweep.project_registry, "all_projects", lambda: ["devkit", "radio"])

    def fake(root, names, fetch=True):
        seen.update(root=root, names=names)
        return []

    monkeypatch.setattr(sweep, "sweep", fake)
    assert sweep.main(["--root", str(tmp_path), "--no-fetch", "--json"]) == 0
    assert seen == {"root": tmp_path, "names": ["devkit", "radio"]}


def test_main_refuses_the_retired_workspace_flag(tmp_path, monkeypatch):
    """`--workspace` named the root by a retired VS Code file; it is a usage error now."""
    monkeypatch.setattr(sweep, "sweep", lambda *a, **k: pytest.fail("swept"))
    refuses_retired_flag(
        monkeypatch,
        sweep.main,
        ["--workspace", str(tmp_path / "w"), "--no-fetch", "--json"],
        "--workspace",
    )


def test_main_stops_on_an_unreadable_or_empty_registry(tmp_path, monkeypatch, capsys):
    def broken():
        raise sweep.project_registry.RegistryError("no projects.toml at x")

    monkeypatch.setattr(sweep.project_registry, "all_projects", broken)
    _no_git(monkeypatch)
    assert sweep.main(["--root", str(tmp_path)]) == 2
    assert "no projects.toml at x" in capsys.readouterr().err
    monkeypatch.setattr(sweep.project_registry, "all_projects", lambda: [])
    assert sweep.main(["--root", str(tmp_path)]) == 2
    assert "no checkouts registered" in capsys.readouterr().err


def test_main_refuses_an_only_name_the_registry_lacks(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sweep.project_registry, "all_projects", lambda: ["devkit"])
    _no_git(monkeypatch)
    assert sweep.main(["--root", str(tmp_path), "--only", "devkt"]) == 2
    assert "devkt, which is not registered" in capsys.readouterr().err


def test_only_restricts_the_sweep_to_the_named_checkouts():
    names = ["carameli", "carameli-b", "devkit"]
    assert sweep.select(names, ["devkit"]) == (["devkit"], [])
    assert sweep.select(names, ["devkit", "carameli"]) == (["carameli", "devkit"], [])


def test_only_accepts_a_comma_delimited_multi_pick_value():
    names = ["carameli", "carameli-b", "devkit"]
    assert sweep.select(names, ["devkit,carameli"]) == (["carameli", "devkit"], [])


def test_no_only_sweeps_everything():
    names = ["carameli", "devkit"]
    assert sweep.select(names, None) == (names, [])
    assert sweep.select(names, []) == (names, [])


def test_an_unknown_only_name_is_reported_not_ignored():
    """A typo'd --only that swept nothing would report "nothing stranded" -- the one
    answer this tool must never give wrongly."""
    kept, unknown = sweep.select(["carameli", "devkit"], ["caramelli"])
    assert kept == []
    assert unknown == ["caramelli"]


# --- host detection ---------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://github.com/alexandrec90/devkit.git", "github"),
        ("git@github.com:alexandrec90/devkit.git", "github"),
        ("https://x@dev.azure.com/Coll/Proj/_git/Proj", "azure"),
        ("https://gitlab.com/x/y.git", "other"),
        ("", "none"),
    ],
)
def test_remote_host_picks_the_pr_api(url, expected):
    assert sweep.remote_host(url) == expected


def test_porcelain_lines_reduce_to_the_changed_paths():
    text = " M scripts/sweep.py\n?? logs/new.txt\nA  tests/test_sweep.py\n"
    assert sweep.parse_porcelain(text) == (
        "scripts/sweep.py",
        "logs/new.txt",
        "tests/test_sweep.py",
    )


def test_a_renamed_path_is_recorded_where_it_landed():
    # The old path does not exist after the commit; listing it would be a lie.
    assert sweep.parse_porcelain("R  old.py -> new.py\n") == ("new.py",)


def test_a_quoted_path_loses_the_display_quotes():
    assert sweep.parse_porcelain(' M "with space.py"\n') == ("with space.py",)


def test_an_empty_porcelain_is_no_files():
    assert sweep.parse_porcelain("") == ()
    assert sweep.parse_porcelain("\n  \n") == ()


def test_a_status_only_modification_is_not_a_real_change():
    """The leak that filled the port registry. detect-secrets rewrites
    `.secrets.baseline` to something git reports as ` M` and `git diff --quiet` reports
    as identical; `worktree.reapable` reads that as work only this box holds and refuses
    to destroy it on any verdict, so the box keeps its port slot forever."""
    porcelain = " M .secrets.baseline\n M app/main.py\n"
    assert sweep.real_changes(porcelain, ["app/main.py"]) == ("app/main.py",)


def test_an_untracked_file_survives_having_no_diff():
    """`git diff` cannot name a path git has never tracked, so the two halves are
    unioned. Filtering on the diff alone would delete a box's only new file."""
    porcelain = "?? logs/new.txt\n M .secrets.baseline\n"
    assert sweep.real_changes(porcelain, []) == ("logs/new.txt",)


def test_a_quoted_path_matches_the_diff_that_named_it_plainly():
    """Both sides go through `_unquote`, or a path with a space is filtered out for
    looking different to itself."""
    assert sweep.real_changes(' M "with space.py"\n', ['"with space.py"']) == ("with space.py",)
    assert sweep.real_changes(' M "with space.py"\n', ["with space.py"]) == ("with space.py",)


def test_inspect_counts_the_phantom_it_filtered_out(tmp_path):
    """Dropping the phantom from `dirty` is right and is not the whole answer: `git
    worktree remove` runs its own check with status semantics, so the box this reads as
    clean is one git refuses to remove. `worktree.phantom_only_dirt` is the only reader,
    and without a count there is nothing for it to read."""
    state = inspect_with(
        tmp_path,
        {
            **INSPECT_REPLIES,
            ("status", "--porcelain"): " M .secrets.baseline\n",
            ("diff", "--name-only", "HEAD"): "",
        },
    )
    assert state.dirty == 0
    assert state.phantom_dirty == 1


def test_inspect_counts_no_phantom_when_the_diff_backs_the_status(tmp_path):
    """The ordinary case, and the one the count must not fire on: a real edit."""
    state = inspect_with(
        tmp_path,
        {
            **INSPECT_REPLIES,
            ("status", "--porcelain"): " M app.py\n",
            ("diff", "--name-only", "HEAD"): "app.py",
        },
    )
    assert state.dirty == 1
    assert state.phantom_dirty == 0


def test_real_changes_keeps_the_order_git_reported():
    porcelain = " M b.py\n?? c.txt\n M a.py\n"
    assert sweep.real_changes(porcelain, ["a.py", "b.py"]) == ("b.py", "c.txt", "a.py")


def test_untracked_paths_reads_only_the_question_marks():
    assert sweep.untracked_paths(" M a.py\n?? b.txt\nA  c.py\n") == frozenset({"b.txt"})


def test_inspect_drops_a_tracked_path_no_diff_confirms(tmp_path):
    state = inspect_with(
        tmp_path,
        {
            **INSPECT_REPLIES,
            ("status", "--porcelain"): " M .secrets.baseline\n M app.py\n",
            ("diff", "--name-only", "HEAD"): "app.py\n",
        },
    )
    assert state.dirty_files == ("app.py",)
    assert state.dirty == 1


def test_inspect_keeps_every_path_when_the_diff_call_fails(tmp_path):
    """Fails towards holding. A checkout with no HEAD answers nothing, and a box is
    never destroyed on the strength of a git call that did not run."""
    state = inspect_with(
        tmp_path,
        {**INSPECT_REPLIES, ("status", "--porcelain"): " M .secrets.baseline\n M app.py\n"},
    )
    assert state.dirty_files == (".secrets.baseline", "app.py")


def test_inspect_does_not_ask_for_a_diff_when_the_tree_is_clean(tmp_path):
    """One process per checkout matters at sweep's scale, and there is nothing to
    filter: no porcelain line, no path to drop."""
    asked: list[tuple[str, ...]] = []

    class Recording(ScriptedGit):
        def __call__(self, *args: str):
            asked.append(args)
            return super().__call__(*args)

    (tmp_path / ".git").mkdir()
    git = Recording({**INSPECT_REPLIES, ("status", "--porcelain"): ""})
    sweep.inspect("proj", tmp_path, git=git, fetch=False)
    assert not [args for args in asked if args[:1] == ("diff",)]


def test_ahead_behind_survives_unparseable_output():
    assert sweep.parse_ahead_behind("4\t2") == (4, 2)
    assert sweep.parse_ahead_behind("") == (0, 0)
    assert sweep.parse_ahead_behind("fatal: bad revision") == (0, 0)


# --- classification: the default branch is where work strands ---------------


def test_dirty_on_the_default_branch_needs_a_branch_not_a_ship():
    # ship.py's is_shippable() refuses on the default branch, so a sweep that
    # called /ship here would just collect exit 3 and leave the work sitting.
    verdict, reason = classify(on_default(dirty=58))
    assert verdict == sweep.NEEDS_BRANCH
    assert "58 uncommitted" in reason


def test_untracked_files_alone_do_not_hold_a_home_branch_behind_origin():
    """12900339: a stray `.env.bak-20261210` held sports_betting's main 4 commits behind.
    Git fast-forwards past a file it does not track, and refuses one it would overwrite."""
    verdict, reason = classify(on_default(dirty=1, untracked=1, behind=4))
    assert verdict == sweep.NEEDS_PULL
    assert reason == "4 commit(s) behind origin/main; 1 untracked file(s) left as they are"
    assert not sweep.sync_plan(on_default(dirty=1, untracked=1, behind=4), verdict).refusal
    assert classify(on_default(dirty=1, untracked=1)) == (
        sweep.CLEAN,
        "up to date; 1 untracked file(s) left as they are",
    )
    assert classify(on_default(dirty=2, untracked=1, behind=4))[0] == sweep.NEEDS_BRANCH
    assert classify(on_default(dirty=1, untracked=1, ahead=1))[0] == sweep.NEEDS_BRANCH


def test_inspect_counts_the_untracked_files_within_dirty(tmp_path):
    state = inspect_with(
        tmp_path,
        {
            **INSPECT_REPLIES,
            ("status", "--porcelain"): " M app.py\n?? .env.bak\n",
            ("diff", "--name-only", "HEAD"): "app.py\n",
        },
    )
    assert (state.dirty, state.untracked) == (2, 1)


def test_commits_made_straight_to_the_default_branch_also_need_a_branch():
    verdict, reason = classify(on_default(ahead=2))
    assert verdict == sweep.NEEDS_BRANCH
    assert "straight to main" in reason


def test_dirty_and_ahead_on_the_default_branch_reports_both():
    _, reason = classify(on_default(dirty=3, ahead=2))
    assert "3 uncommitted" in reason
    assert "2 unpushed" in reason


def test_clean_but_behind_on_the_default_branch_only_needs_a_pull():
    assert classify(on_default(behind=31))[0] == sweep.NEEDS_PULL


def test_clean_and_current_on_the_default_branch_is_clean():
    assert classify(on_default())[0] == sweep.CLEAN


# --- classification: feature branches ---------------------------------------


def test_dirty_feature_branch_is_ready_to_ship():
    assert classify(on_feature(dirty=4))[0] == sweep.READY


def test_never_pushed_feature_branch_is_ready_to_ship():
    assert classify(on_feature(upstream="", unpushed=-1))[0] == sweep.READY


def test_locally_ahead_of_upstream_is_ready_to_ship():
    assert classify(on_feature(ahead=3, unpushed=2))[0] == sweep.READY


def test_fully_pushed_feature_branch_needs_its_pr_confirmed():
    assert classify(on_feature())[0] == sweep.NEEDS_PR


def test_task_branch_with_nothing_on_it_is_spent_not_clean():
    # Merged, or cut and never used. Either way the worktree is still parked on it,
    # so there is something for --sync to do -- reporting `clean` here is what made
    # "nothing stranded" print while a checkout sat on a dead branch.
    verdict, reason = classify(on_feature(ahead=0, unpushed=0))
    assert verdict == sweep.SPENT
    assert "spent" in reason


# --- classification: retired task branches ----------------------------------
# The branch policy permanently retires a branch whose PR merged, so git refuses
# every commit to it. Work left on one is stranded exactly like work on a home
# branch -- and before `needs-rebranch` existed it classified as READY, so `--ship`
# planned a commit that was rejected on every single run.


def retired(**overrides) -> State:
    """A task branch whose PR merged: pushed once, remote branch since deleted."""
    return on_feature(upstream="", unpushed=-1, upstream_gone=True, **overrides)


def test_a_retired_branch_carrying_work_needs_a_rebranch():
    verdict, reason = classify(retired(dirty=3))
    assert verdict == sweep.NEEDS_REBRANCH
    assert "3 uncommitted file(s)" in reason
    assert "retired" in reason


def test_a_retired_branch_with_unmerged_commits_also_needs_a_rebranch():
    # Pushing would recreate the deleted branch, and the policy's pre-push hook
    # refuses that for the same reason pre-commit refuses the commit.
    assert classify(retired(dirty=0, ahead=2))[0] == sweep.NEEDS_REBRANCH


def test_a_never_pushed_branch_is_not_retired():
    """The ordinary mid-task state -- cut by the branch-per-task hook, edited, not
    yet pushed. It has no upstream either, and shipping it is exactly right."""
    assert classify(on_feature(dirty=3, ahead=0, upstream="", unpushed=-1))[0] == sweep.READY


def test_a_live_task_branch_is_not_retired():
    assert classify(on_feature(dirty=3))[0] == sweep.READY


def test_a_retired_branch_with_nothing_on_it_is_still_spent():
    """Nothing to preserve, so cutting a branch would only leave a second dead one.
    `--sync` deletes this."""
    assert classify(retired(dirty=0, ahead=0))[0] == sweep.SPENT


def test_a_gone_upstream_on_a_home_branch_is_still_needs_branch():
    """`is_retired` is about task branches. A home branch whose upstream was deleted
    is the original stranding case, and cutting from HEAD is still the fix."""
    assert classify(on_anchor(dirty=2, upstream_gone=True))[0] == sweep.NEEDS_BRANCH


def test_a_merged_pr_retires_a_branch_whose_upstream_config_is_gone():
    """The regression. `branch.<name>.remote` is the cheap signal for "pushed, then
    deleted", but it is only a *convention* that git leaves it behind -- an explicit
    `--unset-upstream`, a re-`checkout -b` over the same name, or any tool that
    rewrites branch config clears it. devkit hit exactly this: PR #22 merged, the
    config entry was empty, so `upstream_gone` was False and the checkout classified
    as READY. `--ship` then planned a commit the pre-commit hook rejects every run.

    The merged PR is what the *hook* keys on, so keying on it here too is what makes
    classification and enforcement unable to disagree.
    """
    state = on_feature(dirty=9, ahead=0, upstream="", unpushed=-1, upstream_gone=False)
    assert classify(state)[0] == sweep.READY, "precondition: the cheap signal misses this"

    verdict, reason = classify(replace(state, pr_merged=True))
    assert verdict == sweep.NEEDS_REBRANCH
    # "remote branch is gone" would be false here: nothing went missing, the config
    # entry was never there. The reason has to name the signal that actually fired.
    assert "whose PR merged" in reason
    assert "remote branch is gone" not in reason


def test_a_merged_pr_with_nothing_carried_is_still_spent():
    """Same rule as `upstream_gone`: retirement only matters when work rides on it."""
    assert classify(on_feature(dirty=0, ahead=0, pr_merged=True))[0] == sweep.SPENT


def test_a_merged_pr_on_a_home_branch_does_not_retire_it():
    """A merged PR whose branch name happens to match a home branch is not this case.
    `is_retired` stays gated on `is_task_branch` for the same reason it always was."""
    assert classify(on_anchor(dirty=2, pr_merged=True))[0] == sweep.NEEDS_BRANCH


# --- classification: long-lived worktree anchors ----------------------------
# `carameli-b` and `ibkr-b` are permanent worktree branches, not task branches.
# Agents without the branch-per-task hook leave work sitting on them.


def test_dirty_on_a_worktree_anchor_needs_a_branch_not_a_ship():
    # ship.py's is_shippable() only refuses the *default* branch, so /ship would
    # happily open a PR from `proj-b` and turn a permanent branch into a PR branch.
    verdict, reason = classify(on_anchor(dirty=4))
    assert verdict == sweep.NEEDS_BRANCH
    assert "4 uncommitted" in reason
    assert "proj-b" in reason
    assert "not a agent/ task branch" in reason


def test_commits_straight_to_an_anchor_also_need_a_branch():
    assert classify(on_anchor(ahead=2))[0] == sweep.NEEDS_BRANCH


def test_a_clean_anchor_behind_the_base_just_needs_a_fast_forward():
    assert classify(on_anchor(behind=5))[0] == sweep.NEEDS_PULL


def test_a_clean_current_anchor_is_clean():
    assert classify(on_anchor())[0] == sweep.CLEAN


def test_a_checkout_already_on_a_task_branch_is_left_alone():
    # The user's "don't cut a second branch for carameli" case: it is already on a
    # managed task branch, so it is ready to ship, not stranded.
    assert classify(on_feature(dirty=9))[0] == sweep.READY


def test_codex_task_branches_are_managed_like_existing_claude_branches():
    assert classify(on_feature(branch="codex/fix-shipping-0813", dirty=1))[0] == sweep.READY


# --- classification: blocked and skipped ------------------------------------


def test_non_git_directory_is_skipped():
    assert classify(State(name="sports_betting", is_git=False))[0] == sweep.SKIPPED


def test_detached_head_is_blocked():
    assert classify(on_default(branch=""))[0] == sweep.BLOCKED


def test_unresolvable_default_branch_is_blocked():
    assert classify(on_default(default_branch=""))[0] == sweep.BLOCKED


def test_missing_origin_is_blocked():
    assert classify(on_feature(host="none"))[0] == sweep.BLOCKED


# --- plans ------------------------------------------------------------------


def test_stranded_work_is_told_to_cut_a_branch_before_shipping():
    state = on_default(dirty=7)
    plan = plan_for(state, sweep.NEEDS_BRANCH)
    assert "agent/" in plan[0]
    assert plan[-1].startswith("/ship")


def test_a_retired_branch_is_told_to_rebranch_before_shipping():
    plan = plan_for(retired(dirty=3), sweep.NEEDS_REBRANCH)
    assert any("--branch" in step for step in plan)
    assert any("retired" in step for step in plan)


def test_a_stale_branch_rebases_before_it_ships():
    plan = plan_for(on_feature(dirty=1, behind=4), sweep.READY)
    assert any("rebase origin/main" in step for step in plan)
    assert not any("merge origin/main" in step for step in plan)


def test_a_stale_branch_with_a_pr_merges_instead_of_rebasing():
    # Rebasing a branch with an open PR detaches its review threads.
    plan = plan_for(on_feature(behind=4), sweep.NEEDS_PR)
    assert any("merge origin/main" in step for step in plan)


def test_an_up_to_date_branch_gets_no_sync_step():
    assert not any("origin/main" in step for step in plan_for(on_feature(dirty=1), sweep.READY))


def test_conflicts_are_never_auto_resolved():
    plan = plan_for(on_feature(dirty=1, behind=2), sweep.READY)
    assert any("never auto-resolve" in step for step in plan)


# --- home_ref: where a worktree parks between tasks -------------------------


def test_a_recorded_anchor_wins():
    assert sweep.home_ref(on_feature(anchor="proj-b", linked=True)) == "proj-b"


def test_a_checkout_already_on_a_home_branch_is_already_there():
    assert sweep.home_ref(on_anchor()) == "proj-b"
    assert sweep.home_ref(on_default()) == "main"


def test_a_primary_worktree_falls_back_to_the_default_branch():
    assert sweep.home_ref(on_feature()) == "main"


def test_a_linked_worktree_falls_back_to_a_branch_named_after_its_directory():
    # It cannot use the default branch -- the primary worktree has it checked out.
    state = on_feature(name="proj-b", linked=True, local_branches=("main", "proj-b"))
    assert sweep.home_ref(state) == "proj-b"


def test_a_linked_worktree_with_no_resolvable_home_refuses_to_guess():
    # `ibkr_trader-b` the directory vs `ibkr-b` the branch: the names do not match,
    # so there is nothing to infer and sync must say so rather than pick.
    state = on_feature(name="ibkr_trader-b", linked=True, local_branches=("main", "ibkr-b"))
    assert sweep.home_ref(state) == ""
    assert sweep.sync_plan(state, sweep.SPENT).refusal


# --- step 1: --branch --------------------------------------------------------


def test_branching_cuts_a_task_branch_off_head_carrying_the_dirty_tree():
    plan = sweep.branch_plan(on_default(dirty=29), slug="sweep", today=DATE)
    assert plan.steps[0] == ("checkout", "-b", "agent/sweep-0729")
    # No base ref: branching off HEAD is what carries uncommitted work across.
    assert not any("origin/main" in step[-1] for step in plan.steps if step[0] == "checkout")


def test_branching_records_where_the_work_came_from():
    assert sweep.branch_plan(on_anchor(dirty=4), today=DATE).anchor == "proj-b"


def test_branching_resets_a_home_branch_that_carried_commits():
    # Safe only here: the commits are already on the new branch. Leaving it would
    # diverge the home branch forever once the PR merges as a squash.
    plan = sweep.branch_plan(on_default(ahead=2), today=DATE)
    assert plan.steps[1] == ("branch", "-f", "main", "origin/main")


def test_branching_leaves_an_unmoved_home_branch_alone():
    plan = sweep.branch_plan(on_default(dirty=3), today=DATE)
    assert not any(step[0] == "branch" for step in plan.steps)


def test_branching_refuses_a_checkout_already_on_a_task_branch():
    assert sweep.branch_plan(on_feature(dirty=9), today=DATE).refusal


def test_rebranching_cuts_a_fresh_branch_under_a_retired_one():
    plan = sweep.branch_plan(retired(dirty=3), today=DATE)
    assert not plan.refusal
    assert plan.steps[0][:2] == ("checkout", "-b")
    # Off HEAD, like every other cut here: a retired branch is normally behind the
    # base, and starting from the base could clobber the work being rescued.
    assert len(plan.steps[0]) == 3


def test_rebranching_keeps_the_topic_the_branch_was_named_for():
    """The retired branch was named from the task's own prompt, which is a better
    topic than any slug one workspace-wide sweep could supply."""
    plan = sweep.branch_plan(retired(dirty=1), slug="sweep", today=DATE)
    assert plan.steps[0][-1] == "agent/thing-0729"


def test_rebranching_never_records_the_dead_branch_as_home():
    """`anchor` is where `--sync` parks the worktree. Recording a retired task
    branch would send it straight back to the branch this cut exists to leave."""
    assert sweep.branch_plan(retired(dirty=1), today=DATE).anchor == ""


def test_rebranching_never_rewrites_the_retired_branch():
    """The home-branch reset is safe only because a home branch is not merged. This
    one is, so it belongs to `--sync`, which deletes it."""
    plan = sweep.branch_plan(retired(dirty=1, ahead=2), today=DATE)
    assert not any(step[0] == "branch" for step in plan.steps)


def test_the_slug_names_the_branch():
    # There is no prompt here to derive a topic from, so the caller supplies one;
    # `sweep` is the honest default rather than a fabricated description.
    plan = sweep.branch_plan(on_default(dirty=29), slug="ingestion connector settings", today=DATE)
    assert plan.steps[0][-1] == "agent/ingestion-connector-settings-0729"


def test_branch_names_do_not_collide_with_existing_ones():
    state = on_default(dirty=1, local_branches=("main", "agent/sweep-0729"))
    assert sweep.branch_plan(state, today=DATE).steps[0][-1] == "agent/sweep-0729-2"


def branch_sibling_pair(store="/repo/.git", **overrides):
    """Two worktrees of one repo, both stranded, both about to cut a branch.

    The `ibkr_trader`/`ibkr_trader-b` shape: one ref store, so `local_branches` is
    the same list for both and `branch_plan` independently picks the same free
    name for each.
    """
    primary = on_default(name="proj", dirty=9, git_common_dir=store, **overrides)
    linked = on_anchor(name="proj-b", dirty=3, git_common_dir=store, **overrides)
    return [(s, sweep.branch_plan(s, today=DATE)) for s in (primary, linked)]


def test_siblings_sharing_a_ref_store_plan_the_same_branch_name():
    """The bug, before the fix: nothing in `branch_plan` can see the other worktree."""
    (_, first), (_, second) = branch_sibling_pair()
    assert first.steps[0] == second.steps[0] == ("checkout", "-b", "agent/sweep-0729")


def test_dedupe_branch_names_bumps_the_second_sibling():
    """The regression test for `fatal: a branch named 'agent/sweep-0802' already
    exists` -- the second worktree was left stranded while the run reported OK."""
    first, second = sweep.dedupe_branch_names(branch_sibling_pair())
    assert first.steps[0] == ("checkout", "-b", "agent/sweep-0729")
    assert second.steps[0] == ("checkout", "-b", "agent/sweep-0729-2")


def test_dedupe_branch_names_keeps_bumping_past_a_taken_suffix():
    pairs = branch_sibling_pair()
    third = on_anchor(name="proj-c", dirty=1, git_common_dir="/repo/.git")
    pairs.append((third, sweep.branch_plan(third, today=DATE)))
    names = [plan.steps[0][-1] for plan in sweep.dedupe_branch_names(pairs)]
    assert names == ["agent/sweep-0729", "agent/sweep-0729-2", "agent/sweep-0729-3"]


def test_dedupe_branch_names_leaves_separate_clones_alone():
    """Two clones have two ref stores, so the same name in each is not a collision
    -- bumping one would name it after a conflict that does not exist."""
    pairs = branch_sibling_pair()
    pairs[1] = (replace(pairs[1][0], git_common_dir="/other/.git"), pairs[1][1])
    first, second = sweep.dedupe_branch_names(pairs)
    assert first.steps[0] == second.steps[0] == ("checkout", "-b", "agent/sweep-0729")


def test_dedupe_branch_names_does_not_pool_checkouts_git_would_not_identify():
    first, second = sweep.dedupe_branch_names(branch_sibling_pair(store=""))
    assert first.steps[0] == second.steps[0] == ("checkout", "-b", "agent/sweep-0729")


def test_dedupe_branch_names_preserves_the_rest_of_the_plan():
    # The bumped sibling still resets its home branch and records its anchor.
    pairs = branch_sibling_pair(ahead=2)
    _, second = sweep.dedupe_branch_names(pairs)
    assert ("branch", "-f", "proj-b", "origin/main") in second.steps
    assert second.anchor == "proj-b"


# --- step 2: --ship ----------------------------------------------------------


def test_shipping_commits_pushes_and_opens_a_pr():
    plan = sweep.ship_plan(on_feature(dirty=14), sweep.READY)
    assert plan.steps[0] == ("add", "-A")
    assert plan.steps[1][:2] == ("commit", "-m")
    assert plan.steps[2] == ("push", "-u", "origin", "claude/thing-0727")
    assert plan.pr_head == "claude/thing-0727"
    assert plan.pr_base == "main"
    assert plan.pr_title


def test_shipping_carries_the_callers_labels_to_the_pr_plan():
    labels = (sweep.AUTOFIX_LABEL, sweep.AUTOMERGE_LABEL)
    plan = sweep.ship_plan(on_feature(dirty=1), sweep.READY, labels=labels)
    assert plan.pr_labels == labels


def test_the_commit_message_describes_the_sweep_not_the_diff():
    """Nothing read the diff. A subject claiming to summarise it would be invented."""
    message = sweep.commit_message(on_feature(dirty=14, branch="claude/sweep-0802"))
    assert message == "sweep: park stranded work (14 file(s))"


def test_the_branch_supplies_the_scope_not_a_slug():
    """The branch was named from the task's own prompt when the work started. One
    sweep spans every repo, so a slug passed here would claim a shared topic that
    does not exist."""
    message = sweep.commit_message(on_feature(dirty=3, branch="claude/voicemail-drops-0802"))
    assert message == "sweep(voicemail-drops): park stranded work (3 file(s))"


@pytest.mark.parametrize(
    ("branch", "expected"),
    [
        ("claude/voicemail-drops-0802", "voicemail-drops"),
        # The -N collision suffix goes with the date stamp, not the topic.
        ("claude/voicemail-drops-0802-2", "voicemail-drops"),
        ("claude/sweep-0802", "sweep"),
        # A digit-heavy topic must not be mistaken for the stamp.
        ("claude/s-364-changes-file-branch-0802", "s-364-changes-file-branch"),
        ("main", ""),
        ("proj-b", ""),
    ],
)
def test_the_topic_is_recovered_from_the_branch_name(branch, expected):
    assert sweep.branch_topic(branch) == expected


def test_the_default_slug_is_not_repeated_as_a_scope():
    """`sweep` is --branch's "no topic given", not a topic named sweep."""
    assert not sweep.commit_message(on_feature(dirty=1, branch="claude/sweep-0802")).startswith(
        "sweep(sweep)"
    )


def test_a_clean_task_branch_with_nothing_unpushed_only_needs_its_pr():
    # NEEDS_PR: already pushed. Re-pushing is noise; the PR is the missing piece.
    plan = sweep.ship_plan(on_feature(), sweep.NEEDS_PR)
    assert plan.steps == ()
    assert plan.pr_title
    assert plan.acts


def test_a_never_pushed_branch_is_pushed_without_a_commit():
    state = on_feature(dirty=0, ahead=2, upstream="", unpushed=-1)
    steps = sweep.ship_plan(state, sweep.READY).steps
    assert steps == (("push", "-u", "origin", "claude/thing-0727"),)


def test_shipping_refuses_work_still_on_a_home_branch():
    """`--branch` is what moves work onto a task branch. Doing it implicitly here
    would let one --yes take an untouched home branch all the way to a PR."""
    plan = sweep.ship_plan(on_default(dirty=9), sweep.NEEDS_BRANCH)
    assert plan.refusal and "--branch first" in plan.refusal
    assert not plan.acts


def test_shipping_refuses_a_retired_branch_and_names_the_real_problem():
    """The generic refusal says "nothing on a task branch to ship", which is false
    here and sends the reader looking for the wrong thing."""
    plan = sweep.ship_plan(retired(dirty=3), sweep.NEEDS_REBRANCH)
    assert plan.refusal and "--branch first" in plan.refusal
    assert "retired" in plan.refusal
    assert "nothing on a task branch" not in plan.refusal
    assert not plan.acts


def test_shipping_refuses_anything_with_nothing_to_ship():
    for verdict in (sweep.SPENT, sweep.NEEDS_PULL, sweep.CLEAN):
        plan = sweep.ship_plan(on_feature(ahead=0), verdict)
        assert plan.refusal, verdict
        assert not plan.acts, verdict


def test_shipping_refuses_a_blocked_checkout():
    assert sweep.ship_plan(on_default(branch=""), sweep.BLOCKED).refusal


def test_shipping_never_publishes_a_home_branch():
    """The one unrecoverable mistake available to this mode."""
    state = on_default(dirty=5, branch="main")
    assert sweep.ship_plan(state, sweep.READY).refusal
    anchor = on_anchor(dirty=5)
    assert sweep.ship_plan(anchor, sweep.READY).refusal


def test_shipping_never_forces_and_never_bypasses_a_hook():
    """A gate that rejects the tree must stop the ship, not be argued past."""
    banned = {"--force", "-f", "--force-with-lease", "--no-verify", "-n", "--amend"}
    for verdict in (sweep.READY, sweep.NEEDS_PR):
        for state in (on_feature(dirty=7), on_feature(), on_feature(upstream="", unpushed=-1)):
            for step in sweep.ship_plan(state, verdict).steps:
                assert not (banned & set(step)), (state, step)
                assert step[0] not in {"reset", "rebase", "clean", "restore"}, step
                # Only ever this worktree's own task branch, only ever to origin.
                if step[0] == "push":
                    assert step[1:] == ("-u", "origin", state.branch), step


def test_the_pr_body_says_where_the_work_came_from_and_that_nothing_read_it():
    state = on_feature(dirty=2, dirty_files=("a.py", "b.py"), anchor="proj-b")
    body = sweep.pr_body(state)
    assert "proj-b" in body
    assert "Nothing has reviewed this" in body
    assert "- `a.py`" in body and "- `b.py`" in body


def test_the_pr_body_truncates_a_very_long_file_list():
    files = tuple(f"file{i}.py" for i in range(364))
    body = sweep.pr_body(on_feature(dirty=364, dirty_files=files), limit=50)
    assert "- `file0.py`" in body
    assert "- `file49.py`" in body
    assert "- `file50.py`" not in body
    assert "and 314 more" in body


def test_the_pr_body_degrades_to_the_count_without_a_file_list():
    body = sweep.pr_body(on_feature(dirty=5))
    assert "Changed paths" not in body
    assert body.strip()


def test_ship_mode_passes_labels_to_every_ship_plan(monkeypatch):
    state = on_feature(dirty=1)
    result = sweep.Result(state, sweep.READY, "ready")
    seen = []

    def labelled_plan(candidate, verdict, *, labels=()):
        seen.append((candidate, verdict, labels))
        return sweep.Plan(refusal="captured")

    monkeypatch.setattr(sweep, "ship_plan", labelled_plan)
    sweep.run_mode(Path("/ws"), [result], "ship", apply=False, labels=("autofix",))

    assert seen == [(state, sweep.READY, ("autofix",))]


# --- step 3: --sync ----------------------------------------------------------


def test_sync_returns_a_spent_worktree_home_and_deletes_the_branch():
    state = on_feature(ahead=0, unpushed=0, local_branches=("main", "claude/thing-0727"))
    steps = sweep.sync_plan(state, sweep.SPENT).steps
    assert ("checkout", "main") in steps
    assert ("merge", "--ff-only", "origin/main") in steps
    assert ("branch", "-d", "claude/thing-0727") in steps


def test_sync_deletes_the_branch_only_after_moving_off_it():
    # Order is the safety property: `branch -d` on a checked-out branch fails.
    steps = sweep.sync_plan(on_feature(ahead=0, unpushed=0), sweep.SPENT).steps
    assert steps.index(("checkout", "main")) < steps.index(("branch", "-d", "claude/thing-0727"))


def test_sync_never_force_deletes():
    state = on_feature(ahead=0, unpushed=0, merged_task_branches=("claude/old-0701",))
    assert all(step[:2] != ("branch", "-D") for step in sweep.sync_plan(state, sweep.SPENT).steps)


def test_sync_never_rewrites_history():
    # --ff-only is the whole safety story: a diverged branch errors, never merges.
    steps = sweep.sync_plan(on_default(behind=3), sweep.NEEDS_PULL).steps
    merges = [step for step in steps if step[0] == "merge"]
    assert merges and all("--ff-only" in step for step in merges)
    assert not any(step[0] in {"rebase", "reset", "push"} for step in steps)


def test_sync_takes_the_pass_s_checkout_to_green_and_never_past_it():
    """Reconcile syncs every checkout every 15 minutes. Taken to the tip, the checkout the
    pass runs from would reach the commit a bad merge just broke, which following `green`
    exists to prevent, and `merge --ff-only` could not bring it back."""
    state = replace(on_default(behind=3), follows="origin/green")
    merges = [step for step in sweep.sync_plan(state, sweep.NEEDS_PULL).steps if step[0] == "merge"]
    assert merges == [("merge", "--ff-only", "origin/green")]


def test_sync_takes_any_other_checkout_to_its_default_branch():
    merges = [
        step
        for step in sweep.sync_plan(on_default(behind=3), sweep.NEEDS_PULL).steps
        if step[0] == "merge"
    ]
    assert merges == [("merge", "--ff-only", "origin/main")]


def test_follows_names_green_only_for_devkit_s_own_checkout(tmp_path):
    def answering(code: int):
        return lambda *args: subprocess.CompletedProcess(args, code, "", "")

    assert sweep.follows(tmp_path, answering(0)) == "", "a project's checkout is only read"
    (tmp_path / "scripts").mkdir()
    # Every consumer carries the vendored manifest module; that must not make it devkit.
    (tmp_path / "scripts" / "devkit_manifest.py").write_text("", encoding="utf-8")
    assert sweep.follows(tmp_path, answering(0)) == "", "a consumer holding vendored files"
    (tmp_path / sweep.DEVKIT_ONLY).write_text("", encoding="utf-8")
    assert sweep.follows(tmp_path, answering(0)) == "origin/green"
    assert sweep.follows(tmp_path, answering(1)) == "", "before its gate has ever passed"


def test_the_devkit_only_marker_reaches_no_consumer():
    """`follows` holds a checkout on `green` by this file, so a consumer that received it
    would be held on its own `green`, which nothing there advances on the PC's behalf."""
    marker = sweep.DEVKIT_ONLY.as_posix()
    assert (sweep.REPO_ROOT / marker).is_file()
    assert marker not in devkit_manifest.MANIFEST
    assert not (sweep.REPO_ROOT / "templates" / "core" / marker).exists()


def test_sync_reaps_merged_task_branches_it_is_not_standing_on():
    state = on_default(merged_task_branches=("claude/a-0701", "claude/b-0702"))
    steps = sweep.sync_plan(state, sweep.CLEAN).steps
    assert ("branch", "-d", "claude/a-0701") in steps
    assert ("branch", "-d", "claude/b-0702") in steps


def test_worktree_branches_are_parsed_from_the_porcelain_listing():
    text = (
        "worktree C:/x/carameli\nHEAD abc\nbranch refs/heads/claude/thing-0727\n\n"
        "worktree C:/x/carameli-b\nHEAD abc\nbranch refs/heads/carameli-b\n\n"
        "worktree C:/x/detached\nHEAD abc\ndetached\n"
    )
    assert sweep.parse_worktree_branches(text) == ("claude/thing-0727", "carameli-b")


def test_branch_upstreams_are_parsed_from_the_for_each_ref_listing():
    """`%(upstream:track)` is git's own answer to the question `branch -d` asks.
    Only `ahead` means `-d` will refuse: `behind` and an equal upstream make the
    branch an ancestor of it, and `[gone]` means there is no upstream ref left to
    consult, so `-d` falls back to HEAD."""
    text = (
        "main\t\n"
        "claude/rebased-0804\t[ahead 1]\n"
        "claude/diverged-0805\t[ahead 2, behind 3]\n"
        "claude/behind-0806\t[behind 8]\n"
        "claude/merged-0807\t[gone]\n"
        "proj-b\t\n"
    )
    names, ahead = sweep.parse_branch_upstreams(text)
    assert names == (
        "main",
        "claude/rebased-0804",
        "claude/diverged-0805",
        "claude/behind-0806",
        "claude/merged-0807",
        "proj-b",
    )
    assert ahead == ("claude/rebased-0804", "claude/diverged-0805")


def test_branch_upstreams_survive_a_listing_with_no_upstream_column():
    # `_out` returns "" for a git that would not answer, and a bare name is what
    # a branch with no upstream looks like once the trailing tab is stripped.
    assert sweep.parse_branch_upstreams("") == ((), ())
    assert sweep.parse_branch_upstreams("main\n\nproj-b\n") == (("main", "proj-b"), ())


def test_sync_never_deletes_a_branch_a_sibling_worktree_is_on():
    """Reaping is repo-wide, a checkout is per-worktree. `carameli-b` sees the
    branch `carameli` is mid-task on -- merged into the base, so it reads as
    abandoned -- and git would refuse the delete it proposes."""
    state = on_anchor(
        merged_task_branches=("claude/live-0729", "claude/dead-0701"),
        worktree_branches=("claude/live-0729", "proj-b"),
    )
    steps = sweep.sync_plan(state, sweep.CLEAN).steps
    assert ("branch", "-d", "claude/dead-0701") in steps
    assert ("branch", "-d", "claude/live-0729") not in steps


def sibling_pair(store="/repo/.git", **overrides):
    """Two linked worktrees of one repo, both seeing the same merged branch.

    The `carameli`/`carameli-b` shape: `--merged` is answered by the shared ref
    store, so the dead branch is in both states and lands in both plans.
    """
    primary = on_default(
        name="proj",
        merged_task_branches=("claude/dead-0701",),
        worktree_branches=("main", "proj-b"),
        git_common_dir=store,
        **overrides,
    )
    linked = on_anchor(
        merged_task_branches=("claude/dead-0701",),
        worktree_branches=("main", "proj-b"),
        git_common_dir=store,
        **overrides,
    )
    return [(s, sweep.sync_plan(s, sweep.CLEAN)) for s in (primary, linked)]


def test_dedupe_reaps_gives_a_shared_branch_to_the_first_checkout_only():
    """The carameli-b failure: both siblings plan the delete, the first one wins
    it, and the second no longer proposes a branch that will already be gone."""
    first, second = sweep.dedupe_reaps(sibling_pair())
    assert ("branch", "-d", "claude/dead-0701") in first.steps
    assert ("branch", "-d", "claude/dead-0701") not in second.steps


def test_dedupe_reaps_drops_the_unset_belonging_to_a_duplicate_delete():
    """The unset is part of the delete's claim, not a step of its own. Left behind
    it would run against a branch the winning sibling already deleted, and
    `--unset-upstream` on a branch that is gone is fatal -- aborting the loser's
    plan before it has parked."""
    pairs = sibling_pair(ahead_of_upstream=("claude/dead-0701",))
    first, second = sweep.dedupe_reaps(pairs)
    assert ("branch", "--unset-upstream", "claude/dead-0701") in first.steps
    assert not any(step[:2] == ("branch", "--unset-upstream") for step in second.steps)


def test_dedupe_reaps_leaves_the_loser_its_other_steps():
    # Only the duplicate delete is dropped -- the sibling still parks and fast-forwards.
    _, second = sweep.dedupe_reaps(sibling_pair())
    assert ("merge", "--ff-only", "origin/main") in second.steps


def test_dedupe_reaps_keeps_separate_clones_reaping_their_own_copy():
    """Two clones of one remote have two ref stores and two copies of the branch.
    Deduping them would leave the second copy undeleted forever."""
    pairs = sibling_pair()
    pairs[1] = (replace(pairs[1][0], git_common_dir="/other/.git"), pairs[1][1])
    first, second = sweep.dedupe_reaps(pairs)
    assert ("branch", "-d", "claude/dead-0701") in first.steps
    assert ("branch", "-d", "claude/dead-0701") in second.steps


def test_dedupe_reaps_does_not_pool_checkouts_git_would_not_identify():
    # An empty key is "unknown", not "same as every other unknown".
    first, second = sweep.dedupe_reaps(sibling_pair(store=""))
    assert ("branch", "-d", "claude/dead-0701") in first.steps
    assert ("branch", "-d", "claude/dead-0701") in second.steps


def test_sync_still_deletes_the_spent_branch_this_worktree_is_standing_on():
    # Our own branch is in worktree_branches too, but we check out `home` first.
    state = on_feature(
        ahead=0,
        unpushed=0,
        worktree_branches=("claude/thing-0727", "main"),
    )
    assert ("branch", "-d", "claude/thing-0727") in sweep.sync_plan(state, sweep.SPENT).steps


def test_sync_unsets_a_diverged_upstream_before_deleting_the_branch():
    """The data-lake/sports_betting failure: `--sync` proposed `branch -d` on a
    branch git had itself reported as merged into `origin/main`, and git refused
    it -- because `-d` consults the branch's *upstream* when it has one, and
    `origin/<branch>` still held the pre-rebase commits.

    Unsetting first is what makes `-d` ask the question the sweep actually cares
    about (is this work in the base branch?) instead of a question about pushing.
    """
    state = on_default(
        merged_task_branches=("claude/dead-0701",),
        ahead_of_upstream=("claude/dead-0701",),
    )
    steps = sweep.sync_plan(state, sweep.CLEAN).steps
    unset = steps.index(("branch", "--unset-upstream", "claude/dead-0701"))
    assert steps[unset + 1] == ("branch", "-d", "claude/dead-0701")


def test_sync_does_not_unset_an_upstream_that_would_not_refuse():
    """`--unset-upstream` is fatal on a branch that has none, and a failed step
    aborts the rest of the plan -- so the branches it is emitted for are exactly
    the ones `-d` would otherwise refuse, never every branch being reaped."""
    state = on_default(merged_task_branches=("claude/dead-0701",))
    steps = sweep.sync_plan(state, sweep.CLEAN).steps
    assert ("branch", "-d", "claude/dead-0701") in steps
    assert not any(step[:2] == ("branch", "--unset-upstream") for step in steps)


def test_sync_reaches_for_the_unset_rather_than_the_force():
    # -D would delete the branch whether or not the commits were anywhere else.
    # After the unset, `-d` still refuses unless the work is merged into HEAD.
    state = on_feature(
        ahead=0,
        unpushed=0,
        ahead_of_upstream=("claude/thing-0727",),
    )
    steps = sweep.sync_plan(state, sweep.SPENT).steps
    assert ("branch", "--unset-upstream", "claude/thing-0727") in steps
    assert all(step[:2] != ("branch", "-D") for step in steps)


def test_sync_never_deletes_the_home_branch():
    state = on_anchor(merged_task_branches=("proj-b", "claude/a-0701"))
    steps = sweep.sync_plan(state, sweep.CLEAN).steps
    assert not any(step == ("branch", "-d", "proj-b") for step in steps)


def test_sync_refuses_anything_with_unshipped_work():
    # The ordering the two steps depend on: syncing a PR still in review would move
    # the worktree off the branch under review.
    for verdict in (sweep.READY, sweep.NEEDS_PR, sweep.NEEDS_BRANCH):
        plan = sweep.sync_plan(on_feature(dirty=1), verdict)
        assert plan.refusal, verdict
        assert not plan.steps, verdict


def test_sync_refuses_a_blocked_checkout():
    assert sweep.sync_plan(on_default(branch=""), sweep.BLOCKED).refusal


def test_sync_records_the_home_branch_for_linked_worktrees_only():
    linked = on_feature(ahead=0, name="proj-b", linked=True, local_branches=("main", "proj-b"))
    assert sweep.sync_plan(linked, sweep.SPENT).anchor == "proj-b"
    # A primary can always resolve the default branch, so a stored value would only
    # be one more thing that can go stale.
    assert sweep.sync_plan(on_feature(ahead=0), sweep.SPENT).anchor == ""


def test_sync_skips_the_fetch_when_asked():
    steps = sweep.sync_plan(on_default(), sweep.CLEAN, fetch=False).steps
    assert not any(step[0] == "fetch" for step in steps)


def test_sync_restores_a_phantom_before_the_checkout_and_the_merge():
    """Ten scheduled reconciles failed on ibkr_trader in a row: its nightly job rewrote
    `tickers.txt` with CRLF endings, the checkout read as clean, and `merge --ff-only`
    refused over the file anyway."""
    state = on_feature(ahead=0, unpushed=0, phantom_dirty=1, phantom_files=("tickers.txt",))
    steps = sweep.sync_plan(state, sweep.SPENT).steps
    restore = ("checkout", "--", "tickers.txt")
    assert steps.index(restore) < steps.index(("checkout", "main"))
    assert steps.index(restore) < steps.index(("merge", "--ff-only", "origin/main"))


def test_sync_restores_nothing_on_a_checkout_with_no_phantom():
    steps = sweep.sync_plan(on_default(behind=2), sweep.NEEDS_PULL).steps
    assert not any(step[:2] == ("checkout", "--") for step in steps)


def test_only_an_unstaged_phantom_is_restorable():
    """A staged phantom's index entry is the one copy of something; a real edit and an
    untracked file are work. Only the ` M` line no diff backs is safe to restore."""
    porcelain = " M tickers.txt\nMM staged.txt\n M app.py\n?? new.txt\n"
    kept = sweep.real_changes(porcelain, ["app.py"])
    assert sweep.restorable_phantoms(porcelain, kept) == ("tickers.txt",)


def test_inspect_names_the_restorable_phantom(tmp_path):
    state = inspect_with(
        tmp_path,
        {
            **INSPECT_REPLIES,
            ("status", "--porcelain"): " M tickers.txt\n M app.py\n",
            ("diff", "--name-only", "HEAD"): "app.py",
        },
    )
    assert state.phantom_files == ("tickers.txt",)


def test_inspect_restores_nothing_when_the_diff_could_not_run(tmp_path):
    """Fails towards keeping work: with no diff every porcelain path is real."""
    state = inspect_with(tmp_path, {**INSPECT_REPLIES, ("status", "--porcelain"): " M a.txt\n"})
    assert state.phantom_files == ()


def test_the_sync_plan_merges_over_a_crlf_rewrite_in_a_real_repo(tmp_path):
    """The reconcile failure end to end: git refuses the fast-forward over a file whose
    only change is its line endings, and the plan's steps get it through losslessly."""
    upstream, clone = tmp_path / "up", tmp_path / "co"
    upstream.mkdir()

    def git(where: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(where), "-c", "user.name=t", "-c", "user.email=t@t", *args],
            capture_output=True,
            text=True,
            check=False,
        )

    git(upstream, "init", "-q", "-b", "main")
    (upstream / ".gitattributes").write_bytes(b"* text=auto eol=lf\n")
    (upstream / "t.txt").write_bytes(b"A\nB\nC\n")
    git(upstream, "add", "-A")
    git(upstream, "commit", "-q", "-m", "one")
    git(tmp_path, "clone", "-q", str(upstream), str(clone))
    (upstream / "t.txt").write_bytes(b"A\nB\nD\n")
    git(upstream, "commit", "-q", "-am", "two")
    git(clone, "fetch", "-q", "origin")
    (clone / "t.txt").write_bytes(b"A\r\nB\r\nC\r\n")

    state = sweep.inspect("co", clone, fetch=False)
    assert (state.dirty, state.phantom_files) == (0, ("t.txt",))
    refused = git(clone, "merge", "--ff-only", "origin/main")
    assert "would be overwritten by merge" in refused.stderr

    for step in sweep.sync_plan(state, sweep.NEEDS_PULL, fetch=False).steps:
        assert git(clone, *step).returncode == 0, step
    assert (clone / "t.txt").read_bytes() == b"A\nB\nD\n"


# --- the "nothing stranded" contract ----------------------------------------

ALL_VERDICTS = {
    sweep.BLOCKED,
    sweep.NEEDS_BRANCH,
    sweep.NEEDS_REBRANCH,
    sweep.READY,
    sweep.NEEDS_PR,
    sweep.PARKED,
    sweep.NEEDS_PULL,
    sweep.SPENT,
    sweep.CLEAN,
    sweep.SKIPPED,
}

# Every combination of the axes classify() actually branches on. `proj-b` is the
# third branch case -- neither the default branch nor a task branch -- and `linked`
# is the axis home_ref() turns on.
STATES = [
    State(
        name="proj",
        is_git=is_git,
        host=host,
        default_branch=default_branch,
        branch=branch,
        dirty=dirty,
        behind=behind,
        ahead=ahead,
        upstream=upstream,
        unpushed=unpushed,
        upstream_gone=upstream_gone,
        pr_open=pr_open,
        linked=linked,
    )
    for is_git in (True, False)
    for host in ("github", "azure", "none")
    for default_branch in ("main", "")
    for branch in ("main", "claude/x", "proj-b", "")
    for dirty in (0, 5)
    for behind in (0, 3)
    for ahead in (0, 2)
    for linked in (True, False)
    for upstream_gone in (True, False)
    for pr_open in (True, False)
    for upstream, unpushed in (("", -1), ("origin/claude/x", 0), ("origin/claude/x", 2))
]


def test_classify_is_total():
    """No state falls through to an unknown verdict -- nothing can go unclassified."""
    for state in STATES:
        verdict, reason = classify(state)
        assert verdict in ALL_VERDICTS, state
        assert reason, state


def test_every_actionable_verdict_has_a_plan():
    """Anything the sweep flags comes with a concrete next action."""
    for state in STATES:
        verdict, _ = classify(state)
        plan = plan_for(state, verdict)
        if verdict in sweep.TERMINAL:
            assert plan == [], state
        else:
            assert plan, state


def test_actionable_and_terminal_verdicts_partition_the_space():
    assert sweep.ACTIONABLE | sweep.TERMINAL == ALL_VERDICTS
    assert not (sweep.ACTIONABLE & sweep.TERMINAL)


# --- the two-step contract ---------------------------------------------------
# Step 1 ships work out; step 2 tidies up after it merges. Together they have to
# cover every actionable verdict, or "ship them all, then sync them all" leaves
# something behind -- which is the whole point of the sweep.


def test_the_three_steps_cover_every_actionable_verdict():
    handled = sweep.BRANCHABLE | sweep.SHIPPABLE | sweep.SYNCABLE | {sweep.BLOCKED}
    assert handled >= sweep.ACTIONABLE
    # BLOCKED belongs to a human and is deliberately not a mode.
    assert sweep.BLOCKED not in (sweep.BRANCHABLE | sweep.SHIPPABLE | sweep.SYNCABLE)


def test_the_three_modes_never_claim_the_same_verdict():
    """Pairwise disjoint, so `--branch && --ship && --sync` is a pipeline rather
    than three modes fighting over one checkout."""
    assert not (sweep.BRANCHABLE & sweep.SHIPPABLE)
    assert not (sweep.BRANCHABLE & sweep.SYNCABLE)
    assert not (sweep.SHIPPABLE & sweep.SYNCABLE)


def test_every_mutating_plan_either_acts_or_says_why_not():
    """No silent no-ops: a plan with no steps and no refusal reads as 'done' and
    would let a checkout drop out of both steps unnoticed."""
    for state in STATES:
        verdict, _ = classify(state)
        if verdict == sweep.SKIPPED:
            continue
        plan = sweep.sync_plan(state, verdict)
        assert plan.steps or plan.refusal, (state, verdict)
        shipped = sweep.ship_plan(state, verdict)
        assert shipped.acts or shipped.refusal, (state, verdict)
        if verdict in sweep.BRANCHABLE:
            cut = sweep.branch_plan(state, today=DATE)
            assert cut.steps or cut.refusal, state


def test_no_mutating_plan_ever_emits_a_destructive_git_command():
    """The safety envelope, asserted over the whole state space rather than by
    reading the source: every step is one git refuses to run destructively."""
    banned = {"reset", "rebase", "push", "clean", "restore"}
    for state in STATES:
        verdict, _ = classify(state)
        plans = [sweep.sync_plan(state, verdict)]
        if verdict in sweep.BRANCHABLE:
            plans.append(sweep.branch_plan(state, today=DATE))
        for plan in plans:
            for step in plan.steps:
                assert step[0] not in banned, (state, step)
                assert step[:2] != ("branch", "-D"), (state, step)
                if step[0] == "merge":
                    assert "--ff-only" in step, (state, step)
                # `branch -f` only ever retargets the branch the work just left,
                # and only onto the remote's own tip.
                if step[:2] == ("branch", "-f"):
                    assert step[2] == state.branch, (state, step)
                    assert step[3] == f"origin/{state.default_branch}", (state, step)


# --- running a plan ----------------------------------------------------------


class ScriptedGit:
    """A `git(*args)` stand-in answering a canned map of argv prefix -> stdout.

    Anything unmatched exits non-zero, which is what `_out` reads as "git would not
    say" -- the same shape as a real repo that has no such ref or config entry.
    """

    def __init__(self, replies: dict[tuple[str, ...], str]):
        self.replies = replies

    def __call__(self, *args: str):
        for prefix, stdout in self.replies.items():
            if args[: len(prefix)] == prefix:
                return subprocess.CompletedProcess(["git", *args], 0, stdout, "")
        return subprocess.CompletedProcess(["git", *args], 1, "", "fatal: nope")


# The subset of `inspect`'s reads that decide the upstream question. Everything
# else it asks for is left unmatched and degrades to empty, which is fine here.
INSPECT_REPLIES = {
    ("remote", "get-url", "origin"): "https://github.com/o/r.git",
    ("branch", "--show-current"): "claude/thing-0727",
    ("status", "--porcelain"): " M app.py",
}


def inspect_with(tmp_path, replies) -> sweep.State:
    (tmp_path / ".git").mkdir()
    return sweep.inspect("proj", tmp_path, git=ScriptedGit(replies), fetch=False)


def test_inspect_reads_a_deleted_remote_branch_as_a_gone_upstream(tmp_path):
    """A failing `@{u}` says only "no upstream resolves". Deleting the remote branch
    does not clear `branch.<name>.remote`, so the surviving config entry is what
    makes this "pushed, then deleted" rather than "never pushed"."""
    state = inspect_with(
        tmp_path,
        {**INSPECT_REPLIES, ("config", "--get", "branch.claude/thing-0727.remote"): "origin"},
    )
    assert state.upstream == ""
    assert state.upstream_gone


def test_inspect_reads_the_branch_list_and_the_ahead_set_from_one_listing(tmp_path):
    """One `for-each-ref` answers both: which branches exist, and which of them
    carry commits their upstream lacks. Two calls would be two chances to drift."""
    state = inspect_with(
        tmp_path,
        {
            **INSPECT_REPLIES,
            ("for-each-ref",): "main\t\nclaude/thing-0727\t[ahead 1]\n",
        },
    )
    assert state.local_branches == ("main", "claude/thing-0727")
    assert state.ahead_of_upstream == ("claude/thing-0727",)


def test_inspect_reads_a_never_pushed_branch_as_simply_having_no_upstream(tmp_path):
    state = inspect_with(tmp_path, INSPECT_REPLIES)
    assert state.upstream == ""
    assert not state.upstream_gone


def test_read_upstream_counts_unpushed_commits_and_calls_an_unreadable_count_unknown():
    resolved = {("rev-parse",): "origin/x\n", ("config",): "origin\n"}
    counted = ScriptedGit({**resolved, ("rev-list",): "3\n"})
    assert sweep.read_upstream(counted, "x") == ("origin/x", 3, False)
    assert sweep.read_upstream(ScriptedGit(resolved), "x") == ("origin/x", -1, False)
    assert sweep.read_upstream(ScriptedGit({("config",): "origin\n"}), "x") == ("", -1, True)


class ScriptedGh:
    """A `gh(*args)` stand-in returning one canned `pr list` payload.

    Records every call so a test can assert the probe was *not* made: the whole point
    of gating it is that an ordinary sweep does not pay a network round trip per
    checkout, and an assertion on the result alone would not catch a lost gate.
    """

    def __init__(self, payload: str = "[]", returncode: int = 0):
        self.payload = payload
        self.returncode = returncode
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, *args: str):
        self.calls.append(args)
        return subprocess.CompletedProcess(["gh", *args], self.returncode, self.payload, "")


MERGED_PAYLOAD = json.dumps([{"number": 22, "url": "https://github.com/o/r/pull/22"}])

# The devkit case: a task branch carrying uncommitted work, no upstream, and *no*
# surviving `branch.<name>.remote` entry for `upstream_gone` to read.
STRANDED_REPLIES = {**INSPECT_REPLIES, ("rev-list", "--left-right", "--count"): "0\t0"}


def inspect_probing(tmp_path, replies, gh) -> sweep.State:
    (tmp_path / ".git").mkdir(parents=True)
    return sweep.inspect("proj", tmp_path, git=ScriptedGit(replies), gh=gh, fetch=True)


def test_inspect_falls_back_to_a_merged_pr_when_the_upstream_config_is_gone(tmp_path):
    gh = ScriptedGh(MERGED_PAYLOAD)
    state = inspect_probing(tmp_path, STRANDED_REPLIES, gh)
    assert not state.upstream_gone, "the cheap signal cannot see this one"
    assert state.pr_merged
    assert gh.calls, "the probe is the only thing that can catch this state"


def test_inspect_reads_no_merged_pr_as_an_ordinary_mid_task_branch(tmp_path):
    gh = ScriptedGh("[]")
    state = inspect_probing(tmp_path, STRANDED_REPLIES, gh)
    assert not state.pr_merged


def test_inspect_does_not_probe_when_the_upstream_config_already_answered(tmp_path):
    gh = ScriptedGh(MERGED_PAYLOAD)
    state = inspect_probing(
        tmp_path,
        {**STRANDED_REPLIES, ("config", "--get", "branch.claude/thing-0727.remote"): "origin"},
        gh,
    )
    assert state.upstream_gone
    assert not gh.calls


def test_inspect_does_not_probe_a_branch_with_a_live_upstream(tmp_path):
    gh = ScriptedGh(MERGED_PAYLOAD)
    live = {**STRANDED_REPLIES, ("rev-parse", "--abbrev-ref"): "origin/claude/thing-0727"}
    assert not inspect_probing(tmp_path, live, gh).pr_merged
    assert not gh.calls


def test_inspect_does_not_probe_a_clean_checkout(tmp_path):
    """No work riding on the branch means retirement changes no verdict -- `SPENT`
    either way -- so the round trip would buy nothing."""
    gh = ScriptedGh(MERGED_PAYLOAD)
    clean = {**STRANDED_REPLIES, ("status", "--porcelain"): ""}
    assert not inspect_probing(tmp_path, clean, gh).pr_merged
    assert not gh.calls


def test_inspect_does_not_probe_a_home_branch(tmp_path):
    gh = ScriptedGh(MERGED_PAYLOAD)
    home = {**STRANDED_REPLIES, ("branch", "--show-current"): "main"}
    assert not inspect_probing(tmp_path, home, gh).pr_merged
    assert not gh.calls


def test_inspect_skips_the_probe_when_the_network_is_off(tmp_path):
    """`fetch=False` is the no-network mode. A `gh` call is a network call."""
    gh = ScriptedGh(MERGED_PAYLOAD)
    (tmp_path / ".git").mkdir()
    state = sweep.inspect("proj", tmp_path, git=ScriptedGit(STRANDED_REPLIES), gh=gh, fetch=False)
    assert not state.pr_merged
    assert not gh.calls


# --- a primary checkout left on a hand-named branch whose PR merged ----------------
# host-scripts' static checkout sat on `remove-dell-idle-blank` for two weeks after its
# PR squash-merged: not an `agent/` branch, so it read as home, and the one squashed
# commit read as work committed straight to it -- `needs-branch`, which `--sync` never
# acts on -- while its scheduled tasks ran 22 commits of stale scripts.


def on_side(**overrides) -> State:
    """A primary checkout on a hand-named branch, one squashed commit ahead, its remote
    branch deleted on merge."""
    base = {
        "name": "proj",
        "default_branch": "main",
        "branch": "remove-dell-idle-blank",
        "host": "github",
        "ahead": 1,
        "behind": 22,
        "upstream_gone": True,
        "pr_merged": True,
    }
    return State(**{**base, **overrides})


def test_a_merged_side_branch_on_the_primary_is_spent():
    verdict, reason = classify(on_side())
    assert verdict == sweep.SPENT
    assert "remove-dell-idle-blank" in reason


def test_a_merged_side_branch_sends_the_primary_home_to_the_default_branch():
    assert sweep.home_ref(on_side()) == "main"


def test_syncing_a_merged_side_branch_checks_out_main_and_keeps_the_branch():
    state = on_side(local_branches=("main", "remove-dell-idle-blank"))
    steps = sweep.sync_plan(state, sweep.SPENT, fetch=False).steps
    assert steps[0] == ("checkout", "main")
    assert ("merge", "--ff-only", "origin/main") in steps
    assert not any(step[0] == "branch" for step in steps), "a hand-named branch is never reaped"
    plan = plan_for(state, sweep.SPENT)
    assert not any("branch -d" in line for line in plan)


@pytest.mark.parametrize(
    "overrides",
    [
        {"pr_merged": False},  # nothing says it landed: work committed to a home branch
        {"dirty": 2},  # edits on top of the merged work
        {"unpushed": 1},  # commits its own remote never got
        {"linked": True},  # a linked worktree's non-task branch is its anchor
        {"anchor": "remove-dell-idle-blank"},  # recorded as this tree's home
    ],
)
def test_a_side_branch_with_anything_unsettled_is_not_moved(overrides):
    state = on_side(**overrides)
    assert not sweep.is_merged_side_branch(state)
    assert classify(state)[0] != sweep.SPENT


def test_classify_home_reads_a_merged_side_branch_before_its_squashed_commit():
    assert sweep.classify_home(on_side())[0] == sweep.SPENT
    assert sweep.classify_home(on_side(pr_merged=False))[0] == sweep.NEEDS_BRANCH


def test_wants_merged_probe_only_where_the_answer_decides_a_verdict():
    """`pr_merged` is what it is asking, so it must not be an input."""
    assert sweep.wants_merged_probe(on_side(pr_merged=False))
    assert not sweep.wants_merged_probe(on_side(pr_merged=False, dirty=1))
    assert not sweep.wants_merged_probe(on_default())
    assert sweep.wants_merged_probe(on_feature(upstream="", unpushed=-1))
    assert not sweep.wants_merged_probe(on_feature())


def test_merged_task_branches_keeps_task_branches_only():
    git = ScriptedGit({("branch", "--merged"): "main\nagent/x-1211\nremove-dell-idle-blank\n"})
    assert sweep.merged_task_branches(git, "main") == ("agent/x-1211",)
    assert sweep.merged_task_branches(git, "") == ()


SIDE_REPLIES = {
    **INSPECT_REPLIES,
    ("branch", "--show-current"): "remove-dell-idle-blank",
    ("status", "--porcelain"): "",
    ("symbolic-ref",): "refs/remotes/origin/main",
    ("rev-list", "--left-right", "--count"): "22\t1",
}


def test_inspect_asks_github_about_a_clean_side_branch_on_the_primary(tmp_path):
    gh = ScriptedGh(MERGED_PAYLOAD)
    state = inspect_probing(tmp_path, SIDE_REPLIES, gh)
    assert state.pr_merged
    assert gh.calls
    assert classify(state)[0] == sweep.SPENT


def test_inspect_does_not_ask_about_a_dirty_side_branch(tmp_path):
    gh = ScriptedGh(MERGED_PAYLOAD)
    dirty = {**SIDE_REPLIES, ("status", "--porcelain"): " M app.py"}
    assert not inspect_probing(tmp_path, dirty, gh).pr_merged
    assert not gh.calls


def test_inspect_does_not_ask_about_a_linked_worktrees_anchor(tmp_path):
    gh = ScriptedGh(MERGED_PAYLOAD)
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")
    state = sweep.inspect("proj", tmp_path, git=ScriptedGit(SIDE_REPLIES), gh=gh, fetch=True)
    assert not state.pr_merged
    assert not gh.calls


def test_inspect_does_not_ask_about_the_default_branch(tmp_path):
    gh = ScriptedGh(MERGED_PAYLOAD)
    home = {**SIDE_REPLIES, ("branch", "--show-current"): "main"}
    assert not inspect_probing(tmp_path, home, gh).pr_merged
    assert not gh.calls


def test_a_failing_gh_leaves_the_branch_unretired(tmp_path):
    """Fail open, deliberately. An unauthenticated or offline `gh` must not be able to
    invent a retirement -- the cost of missing one is the status quo (git refuses the
    commit and says why), while the cost of inventing one is a rebranch nobody wanted.
    """
    gh = ScriptedGh("not json", returncode=1)
    assert not inspect_probing(tmp_path, STRANDED_REPLIES, gh).pr_merged


def test_a_garbled_gh_payload_leaves_the_branch_unretired(tmp_path):
    assert not inspect_probing(tmp_path, STRANDED_REPLIES, ScriptedGh("not json")).pr_merged


def test_the_probe_asks_only_about_merged_prs_on_this_branch(tmp_path):
    gh = ScriptedGh(MERGED_PAYLOAD)
    inspect_probing(tmp_path, STRANDED_REPLIES, gh)
    argv = gh.calls[0]
    assert argv[:2] == ("pr", "list")
    assert "--head" in argv and "claude/thing-0727" in argv
    assert argv[argv.index("--state") + 1] == "merged"


class FakeGit:
    """A `git(*args)` stand-in that fails on the first step matching `fail_on`."""

    def __init__(self, fail_on: str = ""):
        self.fail_on = fail_on
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, *args: str):
        self.calls.append(args)
        failed = bool(self.fail_on) and self.fail_on in " ".join(args)
        return subprocess.CompletedProcess(
            args=["git", *args],
            returncode=1 if failed else 0,
            stdout="",
            stderr="fatal: nope" if failed else "",
        )


PLAN = sweep.Plan(
    steps=(("checkout", "main"), ("merge", "--ff-only", "origin/main"), ("branch", "-d", "gone")),
    anchor="",
)


def test_a_plan_runs_its_steps_in_order(tmp_path):
    git = FakeGit()
    result = sweep.apply_plan("proj", tmp_path, PLAN, git=git)
    assert result.ok
    assert git.calls == list(PLAN.steps)


def test_a_failing_step_stops_the_rest():
    """The steps are ordered so a later one is only safe once the earlier ones
    landed -- deleting a branch after a checkout that never happened is the exact
    way a safe plan turns destructive."""
    git = FakeGit(fail_on="merge")
    result = sweep.apply_plan("proj", Path("."), PLAN, git=git)
    assert not result.ok
    assert result.failed == "git merge --ff-only origin/main"
    assert "nope" in result.error
    assert ("branch", "-d", "gone") not in git.calls


class RacedGit(FakeGit):
    """Fails each step in `raced` once, as git does when another process moved the ref."""

    def __init__(self, raced: str, error: str):
        super().__init__()
        self.raced, self.error, self.done = raced, error, False

    def __call__(self, *args: str):
        self.calls.append(args)
        if not self.done and self.raced in " ".join(args):
            self.done = True
            return subprocess.CompletedProcess(["git", *args], 128, "", self.error)
        return subprocess.CompletedProcess(["git", *args], 0, "", "")


def test_a_step_that_lost_a_race_for_a_ref_is_run_once_more():
    """85ef9bc3: VS Code's own `git pull` fast-forwarded ibkr_trader in the middle of
    reconcile's merge, and reconcile said the state needed a human. Git writes nothing
    when it cannot take the lock, so the step is run again."""
    error = (
        "fatal: update_ref failed for ref 'HEAD': cannot lock ref 'HEAD': is at "
        "25a9da439efd573c14b1c75e795fc5f8c7912d4b but expected ceca15e8b8dcd14d76475964382c747545f92fbe"
    )
    paused: list[float] = []
    git = RacedGit("merge", error)
    result = sweep.apply_plan("proj", Path("."), PLAN, git=git, pause=paused.append)
    assert result.ok
    assert git.calls.count(("merge", "--ff-only", "origin/main")) == 2
    assert paused == [sweep.REF_RACE_PAUSE]
    lock = RacedGit("checkout", "fatal: Unable to create 'C:/x/.git/index.lock': File exists.")
    assert sweep.apply_plan("proj", Path("."), PLAN, git=lock, pause=paused.append).ok


SCHANNEL = (
    "fatal: unable to access 'https://github.com/alexandrec90/ibkr_trader.git/': "
    "schannel: failed to receive handshake, SSL/TLS connection failed"
)
EMPTY_REPLY = (
    "fatal: unable to access 'https://github.com/alexandrec90/roguelike.git/': "
    "Empty reply from server"
)


def test_a_step_that_failed_on_the_network_is_asked_again():
    """f1373302: the scheduled reconcile's fetch broke off in a TLS handshake and the
    run said the state needed a human; the same fetch went through minutes later."""
    paused: list[float] = []
    git = RacedGit("fetch", SCHANNEL)
    plan = sweep.Plan(
        steps=(("fetch", "--prune", "origin"), ("merge", "--ff-only", "origin/main")), anchor=""
    )
    result = sweep.apply_plan("proj", Path("."), plan, git=git, pause=paused.append)
    assert result.ok
    assert git.calls.count(("fetch", "--prune", "origin")) == 2
    assert paused == [sweep.NETWORK_PAUSE]


def test_a_fetch_github_closed_without_answering_is_asked_again():
    """ce9a7cce: the scheduled reconcile's fetch of roguelike got an empty reply and the
    run said the state needed a human, without asking again."""
    paused: list[float] = []
    git = RacedGit("fetch", EMPTY_REPLY)
    plan = sweep.Plan(steps=(("fetch", "--prune", "origin"),), anchor="")
    assert sweep.apply_plan("proj", Path("."), plan, git=git, pause=paused.append).ok
    assert git.calls.count(("fetch", "--prune", "origin")) == 2
    assert paused == [sweep.NETWORK_PAUSE]


UNREACHABLE = (
    "fatal: unable to access 'https://github.com/alexandrec90/data-lake.git/': "
    "Failed to connect to github.com port 443 after 22354 ms: Could not connect to server"
)


def test_a_fetch_that_could_not_connect_is_asked_again():
    """12a10e2f, 2a325343: two PCs' reconciles, five minutes apart, each failed a fetch
    curl could not connect for, and neither asked again."""
    paused: list[float] = []
    git = RacedGit("fetch", UNREACHABLE)
    plan = sweep.Plan(steps=(("fetch", "--prune", "origin"),), anchor="")
    assert sweep.apply_plan("proj", Path("."), plan, git=git, pause=paused.append).ok
    assert paused == [sweep.NETWORK_PAUSE]


def _failed(error: str) -> sweep.Applied:
    plan = sweep.Plan(steps=(("fetch", "--prune", "origin"),), anchor="")
    return sweep.Applied("proj", plan, failed="git fetch --prune origin", error=error)


def test_a_checkout_origin_never_answered_is_the_next_passs_not_a_failure():
    """12a10e2f recurred after being retired as an outage: a fetch still unreachable
    after every retry is retried by the next pass, so the run is not red over it."""
    ok = sweep.Applied("other", sweep.Plan(steps=(), anchor=""), ran=["git fetch"])
    assert sweep.unreached(_failed(UNREACHABLE)) and not sweep.unreached(ok)
    assert sweep.applied_code([ok, _failed(UNREACHABLE)]) == 0
    report = sweep.render_applied([ok, _failed(UNREACHABLE)])
    assert "next pass" in report and "needs a human" not in report


def test_a_refusal_beside_an_unreachable_origin_still_fails_the_run():
    refused = _failed("fatal: Not possible to fast-forward, aborting.")
    assert sweep.applied_code([refused, _failed(UNREACHABLE)]) == 2
    assert sweep.applied_code([refused]) == 2
    assert "needs a human" in sweep.render_applied([refused, _failed(UNREACHABLE)])
    assert sweep.applied_code([]) == 0


def test_a_network_that_stays_down_fails_after_every_retry():
    paused: list[float] = []
    calls: list[tuple[str, ...]] = []

    def down(*args: str):
        calls.append(args)
        return subprocess.CompletedProcess(["git", *args], 128, "", SCHANNEL)

    assert sweep.run_step(down, ("fetch",), paused.append).returncode == 128
    assert len(calls) == 1 + sweep.NETWORK_RETRIES
    assert paused == [sweep.NETWORK_PAUSE] * sweep.NETWORK_RETRIES


def test_any_other_refusal_is_not_retried():
    paused: list[float] = []
    git = FakeGit(fail_on="merge")
    result = sweep.apply_plan("proj", Path("."), PLAN, git=git, pause=paused.append)
    assert not result.ok and paused == []
    assert git.calls.count(("merge", "--ff-only", "origin/main")) == 1


def test_run_step_reads_a_race_off_stdout_too_and_passes_a_success_straight_through():
    paused: list[float] = []
    calls: list[tuple[str, ...]] = []

    def raced_on_stdout(*args: str):
        calls.append(args)
        if len(calls) == 1:
            return subprocess.CompletedProcess(["git", *args], 1, "error: cannot lock ref", "")
        return subprocess.CompletedProcess(["git", *args], 0, "", "")

    assert sweep.run_step(raced_on_stdout, ("fetch",), paused.append).returncode == 0
    assert calls == [("fetch",), ("fetch",)] and paused == [sweep.REF_RACE_PAUSE]
    clean = FakeGit()
    assert sweep.run_step(clean, ("status",), paused.append).returncode == 0
    assert clean.calls == [("status",)] and len(paused) == 1, "a success is not rerun"


class ReapedGit(FakeGit):
    """Every branch named in `gone` was deleted by another process after the plan was read."""

    def __init__(self, gone: set[str]):
        super().__init__()
        self.gone = gone

    def __call__(self, *args: str):
        self.calls.append(args)
        if args[:3] == ("rev-parse", "--verify", "--quiet") and args[3][len("refs/heads/") :] in (
            self.gone
        ):
            return subprocess.CompletedProcess(["git", *args], 1, "", "")
        if args[:2] == ("branch", "-d") and args[2] in self.gone:
            return subprocess.CompletedProcess(
                ["git", *args], 1, "", f"error: branch '{args[2]}' not found"
            )
        if args[:2] == ("branch", "--unset-upstream") and args[2] in self.gone:
            return subprocess.CompletedProcess(
                ["git", *args], 128, "", f"fatal: branch '{args[2]}' has no upstream information"
            )
        return subprocess.CompletedProcess(["git", *args], 0, "", "")


def test_a_branch_another_process_already_deleted_is_a_reap_done_not_a_failure():
    """3f2e8171: a box reaper deleted `agent/auto/devkit-upgrade-v0-11-56-1009` between
    reconcile's inspection of social-scraper and its `branch -d`, and the pass reported
    "git refused, the state needs a human" over a branch that was exactly as gone as the
    plan wanted it. The steps after it still run."""
    plan = sweep.Plan(
        steps=(
            ("branch", "--unset-upstream", "agent/a"),
            ("branch", "-d", "agent/a"),
            ("branch", "-d", "agent/b"),
        ),
        anchor="",
    )
    git = ReapedGit({"agent/a"})
    result = sweep.apply_plan("proj", Path("."), plan, git=git, pause=lambda _: None)
    assert result.ok, result.error
    assert ("branch", "-d", "agent/b") in git.calls
    assert result.ran == [
        "git branch --unset-upstream agent/a -- the branch was already deleted",
        "git branch -d agent/a -- the branch was already deleted",
        "git branch -d agent/b",
    ]


def test_a_branch_delete_refused_while_the_branch_still_exists_still_fails():
    """Only a branch git confirms is gone is carried past: `not fully merged` on a branch
    that is still there is the refusal `-d` exists to make."""
    git = FakeGit(fail_on="branch -d")
    result = sweep.apply_plan("proj", Path("."), PLAN, git=git, pause=lambda _: None)
    assert not result.ok
    assert result.failed == "git branch -d gone"
    assert ("rev-parse", "--verify", "--quiet", "refs/heads/gone") in git.calls


def test_branch_already_gone_asks_only_about_branch_reap_steps():
    git = ReapedGit({"agent/a"})
    assert sweep.branch_already_gone(git, ("branch", "-d", "agent/a"))
    assert not sweep.branch_already_gone(git, ("branch", "-d", "agent/b"))
    assert not sweep.branch_already_gone(git, ("checkout", "agent/a"))
    assert not sweep.branch_already_gone(git, ("merge", "--ff-only", "origin/main"))
    assert git.calls == [
        ("rev-parse", "--verify", "--quiet", "refs/heads/agent/a"),
        ("rev-parse", "--verify", "--quiet", "refs/heads/agent/b"),
    ]


def test_a_race_lost_twice_still_fails():
    class Always(FakeGit):
        def __call__(self, *args: str):
            self.calls.append(args)
            return subprocess.CompletedProcess(["git", *args], 128, "", "cannot lock ref 'HEAD'")

    git = Always()
    result = sweep.apply_plan("proj", Path("."), PLAN, git=git, pause=lambda _s: None)
    assert not result.ok and "cannot lock ref" in result.error
    assert git.calls == [("checkout", "main")] * 2


class FakeGh:
    """A `gh(*args)` stand-in. `existing` is the URL of the head's open PR, "" for none;
    `merged` the URL a merged one would answer `pr view` with."""

    def __init__(self, existing: str = "", create_fails: str = "", merged: str = ""):
        self.existing = existing
        self.create_fails = create_fails
        self.merged = merged
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, *args: str):
        self.calls.append(args)
        if args[:2] == ("pr", "view"):
            url = self.existing or self.merged
            return subprocess.CompletedProcess(
                args=["gh", *args],
                returncode=0 if url else 1,
                stdout=url,
                stderr="" if url else "no pull requests found",
            )
        if args[:2] == ("pr", "list"):
            assert ("--state", "open") == args[args.index("--state") : args.index("--state") + 2]
            rows = [{"url": self.existing}] if self.existing else []
            return subprocess.CompletedProcess(["gh", *args], 0, json.dumps(rows), "")
        if self.create_fails:
            return subprocess.CompletedProcess(
                args=["gh", *args], returncode=1, stdout="", stderr=self.create_fails
            )
        return subprocess.CompletedProcess(
            args=["gh", *args],
            returncode=0,
            stdout="https://github.com/o/r/pull/7\n",
            stderr="",
        )


SHIP_PLAN = sweep.ship_plan(on_feature(dirty=3), sweep.READY)


def test_the_pr_is_opened_ready_for_review():
    """A draft claims "not finished yet"; these are finished and pushed. What is
    unreviewed is the description, and the body says so in words -- a status flag
    that also suppresses review requests is the wrong tool for saying it."""
    gh = FakeGh()
    url, created, error = sweep.ensure_pr(gh, SHIP_PLAN)
    assert (url, created, error) == ("https://github.com/o/r/pull/7", True, "")
    assert "--draft" not in gh.calls[-1]
    assert gh.calls[-1][2:4] == ("--base", "main")


def test_the_pr_body_still_says_nothing_reviewed_it():
    # The warning moved out of the draft flag and into the text; it must not vanish.
    assert "Nothing has reviewed this" in sweep.pr_body(on_feature(dirty=3))


def test_an_existing_pr_is_reused_rather_than_recreated():
    """--ship has to be re-runnable: `gh pr create` on a branch that already has a
    PR fails with something that reads like a real error."""
    gh = FakeGh(existing="https://github.com/o/r/pull/2")
    url, created, error = sweep.ensure_pr(gh, SHIP_PLAN)
    assert (url, created, error) == ("https://github.com/o/r/pull/2", False, "")
    assert not any(call[:2] == ("pr", "create") for call in gh.calls)


def test_a_merged_pr_on_the_branch_is_not_reused_for_new_commits():
    """Ledger 23b7e686: 73f9d6a was pushed to `agent/fix-harness-ledger-1201-10` after
    its PR #945 merged, and `gh pr view <branch>` answered with #945, so the ship read as
    done and the commit never reached main. A merged PR is not the branch's PR any more."""
    gh = FakeGh(merged="https://github.com/o/r/pull/945")
    url, created, error = sweep.ensure_pr(gh, SHIP_PLAN)
    assert (url, created, error) == ("https://github.com/o/r/pull/7", True, "")
    assert any(call[:2] == ("pr", "create") for call in gh.calls)


def test_open_pr_url_reads_nothing_from_a_failed_or_garbled_listing():
    def answering(code: int, out: str):
        return lambda *args: subprocess.CompletedProcess(["gh", *args], code, out, "")

    assert sweep.open_pr_url(answering(1, ""), "b") == ""
    assert sweep.open_pr_url(answering(0, "not json"), "b") == ""
    assert sweep.open_pr_url(answering(0, '{"url": "x"}'), "b") == ""
    assert sweep.open_pr_url(answering(0, '[{"url": "https://u/pull/3"}]'), "b") == (
        "https://u/pull/3"
    )


def test_a_pr_the_view_missed_is_reused_from_the_refusal_that_names_it():
    """12b705c9: the view said no PR, and `gh pr create` then refused with this, so the
    ship was filed as failed while agent-terminal's #7 stood open on the branch."""
    refusal = (
        'a pull request for branch "worktree-unified-swimming-quilt" into branch "main" '
        "already exists:\nhttps://github.com/alexandrec90/agent-terminal/pull/7"
    )
    calls = []

    def gh(*args):
        calls.append(args)
        refused = args[:2] in (("pr", "list"), ("pr", "create"))
        said = refusal if args[:2] == ("pr", "create") else ""
        return subprocess.CompletedProcess(["gh", *args], int(refused), "", said)

    url, created, error = sweep.ensure_pr(gh, LABELED_PLAN)
    assert (url, created) == ("https://github.com/alexandrec90/agent-terminal/pull/7", False)
    assert error == ""
    assert ("pr", "edit", "agent/upgrade", "--add-label", "automerge") in calls


def test_a_failed_pr_creation_is_reported_not_swallowed():
    _, created, error = sweep.ensure_pr(FakeGh(create_fails="gh: not authenticated"), SHIP_PLAN)
    assert not created
    assert "not authenticated" in error


@pytest.mark.parametrize(
    ("said", "transient"),
    [
        # a0287c8b, 4d942641: how `gh` and a push each word GitHub's own 500.
        ("HTTP 500 (https://api.github.com/repos/o/r/labels/automerge)", True),
        (
            "remote: Internal Server Error\n ! [remote rejected] x -> x (Internal Server Error)",
            True,
        ),
        ("gh: not authenticated", False),
        ("! [rejected] x -> x (non-fast-forward)", False),
        # f1373302: Windows' schannel on a fetch that broke off mid-handshake.
        (SCHANNEL, True),
        # ce9a7cce: curl's words for a connection GitHub closed before answering, and
        # for one dropped mid-read (curl 52 and 56).
        (EMPTY_REPLY, True),
        ("error: RPC failed; curl 56 Recv failure: Connection was reset", True),
        ("fatal: unable to access 'https://github.com/o/r.git/': error: 403", False),
        # 9c48bdc9, 9cde3743: two carameli ships in one pass, each through on the next.
        (
            "pull request create failed: GraphQL: Something went wrong while executing your "
            "query on 2026-11-05T16:03:03Z. Please include `39F5:2DD702` when reporting",
            True,
        ),
        ("remote: fatal error in commit_refs\n ! [remote rejected] x -> x (failure)", True),
        ("GraphQL: Resource not accessible by integration (createPullRequest)", False),
        # 78016688: data-lake's reconcile fetch, GitHub's request timeout.
        (
            "error: RPC failed; HTTP 408 curl 22 The requested URL returned error: 408\n"
            "fatal: expected flush after ref listing",
            True,
        ),
        # 8ce4c80f, 15f252b9: a ship's PR step while the API quota was spent.
        ("pr: GraphQL: API rate limit already exceeded for user ID 5193653.", True),
        (
            "error checking for existing pull request: GraphQL: API rate limit exceeded "
            "for user ID 1.",
            True,
        ),
        ("HTTP 403: You have exceeded a secondary rate limit.", True),
        # 8959f00a, 12a10e2f: curl 7, how git words a connection that never opened.
        (
            "fatal: unable to access 'https://github.com/o/r.git/': Failed to connect to "
            "github.com:443 after 21074 ms: Could not connect to server",
            True,
        ),
        ("curl: (7) Failed to connect to github.com port 443: Couldn't connect to server", True),
    ],
)
def test_transient_tells_githubs_failure_from_a_refusal(said, transient):
    assert sweep.transient(said) is transient


LABELED_PLAN = sweep.Plan(
    pr_title="Adopt devkit v9.9.9",
    pr_body="body",
    pr_head="agent/upgrade",
    pr_base="main",
    pr_labels=(sweep.AUTOMERGE_LABEL,),
)


def test_the_autofix_label_explains_that_the_pr_is_mechanical():
    color, description = sweep.LABEL_SPECS[sweep.AUTOFIX_LABEL]
    assert color != "ededed"
    assert "Mechanical" in description


def test_a_labelled_plan_creates_the_label_before_the_pr_that_wears_it():
    """`gh pr create --label` fails outright on a label the repo has never
    carried, which is every repo before its first labelled PR."""
    gh = FakeGh()
    url, created, error = sweep.ensure_pr(gh, LABELED_PLAN)
    assert (url, created, error) == ("https://github.com/o/r/pull/7", True, "")
    label_at = gh.calls.index(
        (
            "label",
            "create",
            "automerge",
            "--force",
            "--color",
            "0e8a16",
            "--description",
            sweep.LABEL_SPECS["automerge"][1],
        )
    )
    create_at = next(i for i, call in enumerate(gh.calls) if call[:2] == ("pr", "create"))
    assert label_at < create_at
    create = gh.calls[create_at]
    assert ("--label", "automerge") == create[create.index("--label") : create.index("--label") + 2]


def test_a_reused_pr_still_gets_its_labels():
    # A reused PR may predate the caller learning to label; re-running must
    # converge on the labelled state, not skip it as already-shipped.
    gh = FakeGh(existing="https://github.com/o/r/pull/2")
    url, created, error = sweep.ensure_pr(gh, LABELED_PLAN)
    assert (url, created, error) == ("https://github.com/o/r/pull/2", False, "")
    assert ("pr", "edit", "agent/upgrade", "--add-label", "automerge") in gh.calls


def test_a_label_call_the_network_dropped_is_retried_not_failed(monkeypatch):
    """Supervision 2026-10-01: #482 already wore `automerge`, the `--add-label` that
    re-applied it lost its connection, and the ship was filed as failed while the PR went
    on to merge. Both label calls are idempotent, so a dropped one is asked again."""
    monkeypatch.setattr(sweep, "GH_RETRY_DELAYS", (0, 0))
    dropped = (
        'Post "https://api.github.com/graphql": read tcp 172.16.0.2:51964->140.82.114.5:443: '
        "wsarecv: An established connection was aborted by the software in your host machine."
    )

    class Flaky(FakeGh):
        def __init__(self, fails: int, said: str):
            super().__init__(existing="https://github.com/o/r/pull/2")
            self.fails, self.said = fails, said

        def __call__(self, *args: str):
            if args[:2] == ("pr", "edit") and self.fails:
                self.fails -= 1
                self.calls.append(args)
                return subprocess.CompletedProcess(["gh", *args], 1, "", self.said)
            return super().__call__(*args)

    gh = Flaky(2, dropped)
    assert sweep.ensure_pr(gh, LABELED_PLAN)[2] == ""
    assert sum(call[:2] == ("pr", "edit") for call in gh.calls) == 3
    gh = Flaky(3, dropped)
    assert "wsarecv" in sweep.ensure_pr(gh, LABELED_PLAN)[2], "retries run out"
    gh = Flaky(1, "could not add label: 'automerge' not found")
    assert "not found" in sweep.ensure_pr(gh, LABELED_PLAN)[2]
    assert sum(call[:2] == ("pr", "edit") for call in gh.calls) == 1, "a refusal is not retried"


def test_an_unlabelled_plan_issues_no_label_calls():
    gh = FakeGh(existing="https://github.com/o/r/pull/2")
    sweep.ensure_pr(gh, SHIP_PLAN)
    assert not any(call[0] == "label" or call[:2] == ("pr", "edit") for call in gh.calls)


def test_a_label_failure_on_a_reused_pr_is_an_error_that_still_names_the_url():
    """A plan that asked for `automerge` and did not get it is a PR that silently
    waits for the review it was labelled to skip -- but the PR itself is real."""
    url, created, error = sweep.ensure_pr(
        FakeGh(existing="https://github.com/o/r/pull/2", create_fails="gh: boom"), LABELED_PLAN
    )
    assert url == "https://github.com/o/r/pull/2"
    assert not created
    assert "https://github.com/o/r/pull/2" in error
    assert "boom" in error


def test_the_pr_is_opened_only_after_every_git_step_lands():
    """A PR on a branch whose push failed points at a ref the remote does not have."""
    git, gh = FakeGit(fail_on="push"), FakeGh()
    result = sweep.apply_plan("proj", Path("."), SHIP_PLAN, git=git, gh=gh)
    assert not result.ok
    assert result.failed == "git push -u origin claude/thing-0727"
    assert gh.calls == []


def test_a_failed_pr_fails_the_checkout():
    git, gh = FakeGit(), FakeGh(create_fails="gh: not authenticated")
    result = sweep.apply_plan("proj", Path("."), SHIP_PLAN, git=git, gh=gh)
    assert not result.ok
    assert "not authenticated" in result.error


def test_a_shipped_checkout_reports_its_pr_url(tmp_path):
    result = sweep.apply_plan("proj", tmp_path, SHIP_PLAN, git=FakeGit(), gh=FakeGh())
    assert result.ok
    assert result.pr_url == "https://github.com/o/r/pull/7"
    assert result.pr_created
    assert "https://github.com/o/r/pull/7" in sweep.render_applied([result])


def test_a_pr_only_plan_is_still_applied():
    """NEEDS_PR has no git steps at all. Keying the runner off `steps` would drop
    it silently -- the exact shape of bug `acts` exists to prevent."""
    plan = sweep.ship_plan(on_feature(), sweep.NEEDS_PR)
    assert plan.steps == ()
    assert plan.acts
    result = sweep.apply_plan("proj", Path("."), plan, git=FakeGit(), gh=FakeGh())
    assert result.ok and result.pr_url


def test_the_report_is_a_row_per_checkout_then_the_plans_then_the_shared_remotes():
    url = "https://github.com/o/proj"
    ready = sweep.Result(
        on_feature(dirty=2, remote_url=url), sweep.READY, "2 uncommitted", ["commit"]
    )
    clean = sweep.Result(on_default(name="proj-b", remote_url=url), sweep.CLEAN, "clean")
    lines = sweep.render([ready, clean]).splitlines()
    assert lines[0].split() == ["PROJECT", "BRANCH", "DIRTY", "vs", "BASE", "VERDICT"]
    assert lines[2].split() == ["proj", "claude/thing-0727", "2", "-0/+1", sweep.READY]
    assert lines[3].split() == ["proj-b", "main", "0", "-0/+0", sweep.CLEAN]
    assert "1 checkout(s) need action:" in lines
    assert "    1. commit" in lines
    assert lines[-1] == f"  proj, proj-b -> {url}"


def test_a_report_with_nothing_to_do_says_so():
    text = sweep.render([sweep.Result(State(name="p", is_git=False), sweep.SKIPPED, "n/a")])
    assert text.splitlines()[2].split() == ["p", "n/a", "-", "-", sweep.SKIPPED]
    assert text.endswith("Nothing stranded -- every checkout is clean.")


def test_the_ship_dry_run_shows_the_pr_it_would_open():
    result = sweep.Result(on_feature(dirty=3), sweep.READY, "3 uncommitted", [])
    dry = sweep.render_plans("ship", [(result, SHIP_PLAN)], applied=False)
    assert "gh pr create" in dry
    assert "--base main" in dry
    assert "Dry run" in dry


def test_a_refused_plan_runs_nothing():
    git = FakeGit()
    result = sweep.apply_plan("proj", Path("."), sweep.Plan(refusal="has unshipped work"), git=git)
    assert git.calls == []
    assert not result.ok


def test_the_dry_run_prints_the_same_steps_the_real_run_executes():
    """A dry run is only worth having if it is the truth: both renders come from
    the same Plan objects the runner consumes."""
    result = sweep.Result(on_feature(ahead=0), sweep.SPENT, "spent", [])
    plan = sweep.sync_plan(result.state, sweep.SPENT)
    dry = sweep.render_plans("sync", [(result, plan)], applied=False)
    wet = sweep.render_plans("sync", [(result, plan)], applied=True)
    for step in plan.steps:
        assert " ".join(step) in dry
        assert " ".join(step) in wet
    assert "Dry run" in dry and "Dry run" not in wet


def test_refusals_are_reported_not_hidden():
    result = sweep.Result(on_feature(dirty=2), sweep.READY, "2 uncommitted", [])
    plan = sweep.sync_plan(result.state, sweep.READY)
    assert "skipped" in sweep.render_plans("sync", [(result, plan)], applied=False)
    assert plan.refusal in sweep.render_plans("sync", [(result, plan)], applied=False)


# --- exit codes -------------------------------------------------------------


def result(verdict: str) -> sweep.Result:
    return sweep.Result(State(name="p"), verdict, "reason", [])


def test_exit_code_reports_clean_then_actionable_then_blocked():
    assert sweep.exit_code([result(sweep.CLEAN), result(sweep.SKIPPED)]) == 0
    assert sweep.exit_code([result(sweep.CLEAN), result(sweep.READY)]) == 1
    # Blocked outranks actionable: a human is needed either way.
    assert sweep.exit_code([result(sweep.READY), result(sweep.BLOCKED)]) == 2


def _gh(payload: str = "[]", returncode: int = 0):
    def gh(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(list(args), returncode, payload, "")

    return gh


def test_a_merged_pr_is_detected():
    assert sweep.has_merged_pr(_gh('[{"number": 22}]'), "claude/x-0806") is True


def test_no_merged_pr_reads_as_not_retired():
    assert sweep.has_merged_pr(_gh("[]"), "claude/x-0806") is False


@pytest.mark.parametrize(
    "gh",
    [
        _gh("[]", returncode=1),  # gh present but unauthenticated / offline
        _gh("not json"),  # a shape change upstream
        _gh('{"number": 22}'),  # an object where a list was promised
    ],
)
def test_an_unanswerable_gh_fails_open(gh):
    """Inventing a retirement would send `--branch` to cut a branch under work that
    did not need one, on the say-so of an offline `gh`."""
    assert sweep.has_merged_pr(gh, "claude/x-0806") is False


@pytest.mark.parametrize("boom", [FileNotFoundError("gh"), subprocess.TimeoutExpired("gh", 1)])
def test_a_gh_that_cannot_run_at_all_fails_open(boom):
    """Regression: `gh` missing from PATH used to raise straight out of `inspect()`.

    `gh_for` is a bare `subprocess.run`, so on a machine with no `gh` installed the
    call raised `FileNotFoundError` rather than returning non-zero, and every caller
    here reads a returncode. The docstring already promised to fail open on "every
    error path"; the path where the callable raises was not one of them, so a sweep
    on such a machine died with a traceback instead of reporting.
    """

    def gh(*args: str):
        raise boom

    assert sweep.has_merged_pr(gh, "claude/x-0806") is False


# --- a parked checkout: pushed, PR open, and nothing left in the tree --------
#
# The state carameli was found in on 2026-08-23. Something checked a *foreign* task
# branch out in the static checkout; every commit on it was already pushed and its PR
# was open, so the checkout held nothing -- and yet `needs-pr` is outside SYNCABLE and
# nothing in the sweep confirms a PR, so the verdict had no exit. Two days of "stranded
# work: carameli (needs-pr)" at every session start, with `master` frozen behind it.


def test_an_open_pr_is_detected():
    assert sweep.has_open_pr(_gh('[{"number": 200}]'), "claude/x-0806") is True


def test_no_open_pr_leaves_the_checkout_on_needs_pr():
    assert sweep.has_open_pr(_gh("[]"), "claude/x-0806") is False


@pytest.mark.parametrize(
    "gh",
    [
        _gh("[]", returncode=1),  # gh present but unauthenticated / offline
        _gh("not json"),  # a shape change upstream
        _gh('{"number": 200}'),  # an object where a list was promised
        _gh("[{}]", returncode=2),
    ],
)
def test_an_unanswerable_gh_fails_closed_about_an_open_pr(gh):
    """The opposite direction to `has_merged_pr`, and the asymmetry is the point.

    A missed open PR costs nothing -- the verdict stays `needs-pr`, which is exactly
    what it was before this probe existed. An *invented* one sends `--sync` to move a
    checkout off the branch it is standing on, on the say-so of an offline `gh`.
    """
    assert sweep.has_open_pr(gh, "claude/x-0806") is False


@pytest.mark.parametrize("boom", [FileNotFoundError("gh"), subprocess.TimeoutExpired("gh", 1)])
def test_a_gh_that_cannot_run_at_all_fails_closed_about_an_open_pr(boom):
    def gh(*args: str):
        raise boom

    assert sweep.has_open_pr(gh, "claude/x-0806") is False


def test_the_open_probe_asks_only_about_open_prs_on_this_branch():
    calls: list[tuple[str, ...]] = []

    def gh(*args: str):
        calls.append(args)
        return subprocess.CompletedProcess(list(args), 0, "[]", "")

    sweep.has_open_pr(gh, "claude/thing-0727")
    argv = calls[0]
    assert argv[:2] == ("pr", "list")
    assert "--head" in argv and "claude/thing-0727" in argv
    assert argv[argv.index("--state") + 1] == "open"


def test_a_pushed_branch_with_an_open_pr_is_parked_not_needs_pr():
    assert classify(on_feature(pr_open=True))[0] == sweep.PARKED


def test_a_pushed_branch_with_no_open_pr_stays_needs_pr():
    """`pr_open` defaults False, so an unanswerable `gh` lands here -- the old behaviour."""
    assert classify(on_feature())[0] == sweep.NEEDS_PR


@pytest.mark.parametrize(
    "state",
    [
        on_feature(pr_open=True, dirty=1),  # edits in the tree -- ship them
        on_feature(pr_open=True, unpushed=2),  # commits not on the remote yet
        on_feature(pr_open=True, ahead=0),  # nothing on the branch at all
    ],
)
def test_parked_never_outranks_work_still_held_in_the_checkout(state):
    """`PARKED` is syncable, so it must be unreachable from any state a sync could lose.

    Each of these has an open PR *and* something the checkout is still the only home
    for -- or, in the last case, nothing at all, which is `spent` and gets the branch
    deleted rather than kept.
    """
    assert classify(state)[0] != sweep.PARKED


def test_parked_is_actionable_and_syncable():
    assert sweep.PARKED in sweep.ACTIONABLE
    assert sweep.PARKED in sweep.SYNCABLE
    assert sweep.PARKED not in sweep.SHIPPABLE
    assert sweep.PARKED not in sweep.BRANCHABLE


def test_syncing_a_parked_checkout_goes_home_and_keeps_the_branch():
    """The branch is still the one under review, so the checkout leaves it and it stays.

    `sync_plan` scopes its reap to `SPENT`; this asserts the scoping from the outside,
    where widening it to "any task branch we are standing on" would show up.
    """
    state = on_feature(pr_open=True)
    steps = sweep.sync_plan(state, sweep.PARKED).steps
    assert ("checkout", "main") in steps
    assert ("merge", "--ff-only", "origin/main") in steps
    assert not [s for s in steps if s[:2] == ("branch", "-d")]
    assert not [s for s in steps if s[:2] == ("branch", "-D")]


def test_a_parked_checkout_is_told_how_to_come_home():
    """The "nothing stranded" contract: an actionable verdict names its own exit.

    `needs-pr` failed this in substance rather than in form -- it had a plan, but the
    plan was "confirm an open PR exists", which is the thing that was already true.
    """
    steps = sweep.plan_for(on_feature(pr_open=True), sweep.PARKED)
    assert steps
    assert any("checkout main" in s for s in steps)
    assert any("--sync" in s for s in steps)
    assert not any("branch -d" in s for s in steps)


PARKED_REPLIES = {
    ("remote", "get-url", "origin"): "https://github.com/o/r.git",
    ("branch", "--show-current"): "claude/thing-0727",
    ("status", "--porcelain"): "",
    # `ahead` is only measured when a default branch resolves, so this probe has to
    # answer -- unlike the merged-PR fixtures above, whose gate reads `dirty` instead.
    ("rev-parse", "--verify", "--quiet", "refs/remotes/origin/main"): "",
    ("rev-list", "--left-right", "--count"): "0\t1",
    ("rev-parse", "--abbrev-ref"): "origin/claude/thing-0727",
    ("rev-list", "--count"): "0",
}


def test_inspect_probes_for_an_open_pr_on_a_clean_fully_pushed_task_branch(tmp_path):
    gh = ScriptedGh(json.dumps([{"number": 200}]))
    state = inspect_probing(tmp_path, PARKED_REPLIES, gh)
    assert state.pr_open
    assert classify(state)[0] == sweep.PARKED
    assert gh.calls, "the probe is the only thing that can clear this state"


def test_inspect_makes_at_most_one_gh_call_per_checkout(tmp_path):
    """The two probes' gates are mutually exclusive on `upstream`, so a sweep costs the
    same one round trip it did before `pr_open` existed."""
    gh = ScriptedGh(json.dumps([{"number": 200}]))
    inspect_probing(tmp_path / "parked", PARKED_REPLIES, gh)
    assert len(gh.calls) == 1
    merged = ScriptedGh(MERGED_PAYLOAD)
    inspect_probing(tmp_path / "stranded", STRANDED_REPLIES, merged)
    assert len(merged.calls) == 1


@pytest.mark.parametrize(
    "replies",
    [
        {("status", "--porcelain"): " M app.py"},  # dirty -- READY, already decided
        {("rev-list", "--count"): "2"},  # unpushed -- READY, already decided
        {("rev-list", "--left-right", "--count"): "0\t0"},  # spent -- decided either way
        {("branch", "--show-current"): "main"},  # a home branch has no PR to ask about
    ],
)
def test_inspect_does_not_probe_for_an_open_pr_in_an_already_decided_state(tmp_path, replies):
    gh = ScriptedGh(json.dumps([{"number": 200}]))
    state = inspect_probing(tmp_path, {**PARKED_REPLIES, **replies}, gh)
    assert not state.pr_open
    assert not gh.calls


def test_inspect_skips_the_open_pr_probe_when_the_network_is_off(tmp_path):
    gh = ScriptedGh(json.dumps([{"number": 200}]))
    (tmp_path / ".git").mkdir()
    state = sweep.inspect("proj", tmp_path, git=ScriptedGit(PARKED_REPLIES), gh=gh, fetch=False)
    assert not state.pr_open
    assert not gh.calls


# --- resolving the projects root from wherever a script is run ---------------


def test_the_root_sits_above_a_static_checkout(tmp_path):
    assert sweep.projects_root.projects_root(tmp_path / "devkit") == tmp_path


def test_the_root_is_found_from_inside_a_box(tmp_path):
    """A box sits one level deeper, and a box is where an agent runs these scripts.

    Regression: every script but `worktree.py` had its own naive `REPO_ROOT.parent`
    copy, so from a box they resolved `<root>/.worktrees` -- a directory holding no
    checkouts. One script exited 2 naming it; `workspace-status.py` just went quiet.
    """
    box = tmp_path / sweep.BOXES_DIR_NAME / "devkit--topic-0810"
    assert sweep.projects_root.projects_root(box) == tmp_path


def test_the_root_is_found_from_inside_a_claude_worktree(tmp_path):
    """The same failure one directory deeper, and it arrived by a different route.

    `.claude/worktrees/<name>` is where `claude --worktree` and a remote Claude session
    put a worktree, and `scripts/agent-worktree.py` puts one there on purpose so the
    machine has one convention rather than two. Nothing here cut the first of them, so
    every script resolved its root to `<checkout>/.claude/worktrees` -- and that
    directory is exactly the one an agent handed such a worktree is running in.
    """
    inside = tmp_path / "devkit" / ".claude" / "worktrees" / "snoopy-sauteeing-gray"
    assert sweep.projects_root.projects_root(inside) == tmp_path


def test_a_claude_worktree_resolves_to_the_checkout_it_sits_in(tmp_path):
    """Read off the directory rather than the box name, because there is none: this tier
    names its worktrees after the topic alone."""
    inside = tmp_path / "devkit" / ".claude" / "worktrees" / "snoopy-sauteeing-gray"
    assert sweep.source_checkout(inside) == tmp_path / "devkit"


def test_the_worktrees_directory_only_counts_under_dot_claude(tmp_path):
    """Both names have to match, or any directory called `worktrees` two levels down
    would start rewriting where a script thinks its root is."""
    elsewhere = tmp_path / "devkit" / "docs" / "worktrees" / "topic"
    assert sweep.projects_root.projects_root(elsewhere) == elsewhere.parent
    assert sweep.source_checkout(elsewhere) == elsewhere


def test_a_path_too_shallow_to_be_a_claude_worktree_is_not_one():
    """`Path.parents` is what the check walks, and a root-adjacent path has fewer of them
    than it reads -- an IndexError here would be a crash in the one function every
    workspace-aware script calls at import time."""
    assert sweep.cli_worktree_checkout(Path("/worktrees")) is None


def _codex_worktree(home, checkout, name="carameli", digest="2e51"):
    """A worktree where `codex --worktree` cuts one, with the `.git` pointer that is the
    only thing on disk tying it to its checkout."""
    tree = home / "worktrees" / digest / name
    tree.mkdir(parents=True)
    gitdir = checkout / ".git" / "worktrees" / name
    (tree / ".git").write_text(f"gitdir: {gitdir.as_posix()}\n", encoding="utf-8")
    return tree


def test_the_root_is_found_from_inside_a_codex_worktree(tmp_path, monkeypatch):
    """`codex --worktree` cuts under its OWN home rather than inside the checkout, so the
    naive answer is not one directory too deep -- it is on the wrong side of the machine
    entirely, at `~/.codex/worktrees/<digest>`. Nothing reports that:
    `workspace-status.py` degrades to silence.
    """
    home = tmp_path / ".codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    checkout = tmp_path / "ws" / "carameli"
    tree = _codex_worktree(home, checkout)
    assert sweep.projects_root.projects_root(tree) == tmp_path / "ws"
    assert sweep.source_checkout(tree) == checkout


def test_a_codex_worktree_already_removed_falls_back_to_being_its_own_checkout(
    tmp_path, monkeypatch
):
    """The one thing the detached tier gives up: with the directory gone there is no
    `.git` pointer left to read, so this stops being total where the nested tier stays
    pure. Every caller asks from a directory it is standing in, so the answer is
    available exactly when it matters -- and `None` here degrades to the pre-existing
    behaviour rather than to a wrong checkout.
    """
    home = tmp_path / ".codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    gone = home / "worktrees" / "2e51" / "carameli"
    assert sweep.cli_worktree_checkout(gone) is None
    assert sweep.source_checkout(gone) == gone


def test_a_static_checkout_is_its_own_source(tmp_path):
    assert sweep.source_checkout(tmp_path / "devkit") == tmp_path / "devkit"


def test_a_box_resolves_to_the_checkout_it_was_cut_from(tmp_path):
    """Regression: `workspace-status.py` exempts devkit from its adoption check by
    comparing each registered checkout against its own root. From a box that comparison
    missed, so the session-start line reported devkit itself as "never vendored devkit".
    """
    box = tmp_path / sweep.BOXES_DIR_NAME / f"devkit{sweep.NAME_SEP}topic-0810"
    assert sweep.source_checkout(box) == tmp_path / "devkit"


def test_the_project_name_is_read_off_the_box_not_assumed(tmp_path):
    """Project names contain hyphens, which is why the separator is two of them."""
    box = tmp_path / sweep.BOXES_DIR_NAME / f"apt-finder{sweep.NAME_SEP}fix-thing-0810"
    assert sweep.source_checkout(box) == tmp_path / "apt-finder"


def test_shared_remotes_are_called_out():
    url = "https://github.com/alexandrec90/carameli.git"
    results = [
        sweep.Result(State(name="carameli", remote_url=url), sweep.CLEAN, "", []),
        sweep.Result(State(name="carameli-b", remote_url=url), sweep.CLEAN, "", []),
        sweep.Result(State(name="devkit", remote_url="https://x/devkit.git"), sweep.CLEAN, "", []),
    ]
    assert sweep.dedupe_note(results) == {url: ["carameli", "carameli-b"]}


def test_gh_for_runs_gh_in_the_checkout_bounded(monkeypatch, tmp_path):
    """`gh` has no `-C`, so the binding is the working directory; a refusal is returned,
    never raised, because every caller reads `returncode` itself. Every call is bounded:
    the scheduled reconcile runs it, and an unbounded one held the job past its next
    fires until the scheduler's hour limit ended it (fb1f5465)."""
    seen: list = []

    def run(argv, timeout, **kwargs):
        seen.append((argv, timeout, kwargs))
        return subprocess.CompletedProcess(argv, 1, "", "no")

    monkeypatch.setattr(sweep, "run_bounded", run)
    done = sweep.gh_for(tmp_path)("pr", "list")
    assert done.returncode == 1
    [(argv, timeout, kwargs)] = seen
    assert argv == ["gh", "pr", "list"]
    assert kwargs["cwd"] == str(tmp_path) and timeout == sweep.GH_TIMEOUT


@pytest.mark.parametrize(
    ("verb", "bounded"), [("fetch", True), ("ls-remote", True), ("status", False)]
)
def test_git_for_bounds_what_talks_to_the_remote(monkeypatch, tmp_path, verb, bounded):
    """fb1f5465: `sweep.inspect`'s `git fetch` had no timeout, so a fetch stalled on the
    network or an invisible credential prompt held the scheduled reconcile for hours.
    A local verb stays unbounded: a push through a pre-push gate legitimately runs long."""
    seen: list = []
    monkeypatch.setattr(
        sweep, "run_bounded", lambda argv, timeout, **kw: seen.append(timeout) or done_ok(argv)
    )
    sweep.git_for(tmp_path)(verb)
    assert seen == [sweep.NETWORK_TIMEOUT if bounded else None]


def done_ok(argv):
    return subprocess.CompletedProcess(argv, 0, "", "")


def test_a_bounded_run_ends_a_grandchild_holding_its_pipes():
    """The Windows half of fb1f5465: `subprocess.run(timeout=)` kills only the child and
    then waits, unbounded, for its pipes -- which `git fetch`'s `git-remote-https` still
    holds. The whole tree is ended, so the call returns at its timeout."""
    grandchild = "import time; time.sleep(60)"
    child = (
        "import subprocess, sys, time; "
        f"subprocess.Popen([sys.executable, '-c', {grandchild!r}]); time.sleep(60)"
    )
    started = time.monotonic()
    done = sweep.run_bounded([sys.executable, "-c", child], 2)
    assert time.monotonic() - started < 30
    assert done.returncode == sweep.TIMED_OUT and "timed out after 2s" in done.stderr


def test_a_command_is_over_when_it_exits_whatever_child_it_left_holding_its_output():
    """A pipe stays open while anything holds its write end, so `run_bounded` reads a
    command that started a server and exited 0 as a hang until its timeout."""
    child = "import time; time.sleep(8)"
    leaves = (
        "import subprocess, sys; print('started'); sys.stdout.flush(); "
        f"subprocess.Popen([sys.executable, '-c', {child!r}], "
        "stdout=sys.stdout, stderr=sys.stderr)"
    )
    started = time.monotonic()
    done = sweep.run_to_files([sys.executable, "-c", leaves], 30)
    assert time.monotonic() - started < 6
    assert done.returncode == 0 and "started" in done.stdout


def test_a_command_still_running_at_its_timeout_is_ended_with_what_it_said():
    hang = "import time; print('working', flush=True); time.sleep(60)"
    started = time.monotonic()
    done = sweep.run_to_files([sys.executable, "-c", hang], 2)
    assert time.monotonic() - started < 30
    assert done.returncode == sweep.TIMED_OUT and "timed out after 2s" in done.stderr
    assert "working" in done.stdout


def test_until_ends_a_call_at_its_deadline_whatever_the_call_allows():
    """2e2e7804: a fix-pass step made `gh` calls each bounded at 600 s, and the step ran
    past the watchdog's stop. Inside `until`, the deadline ends the call -- a local git
    call with no timeout of its own included -- and past it nothing is started."""
    hang = [sys.executable, "-c", "import time; time.sleep(60)"]
    started = time.monotonic()
    with sweep.until(time.monotonic() + 1):
        done = sweep.run_bounded(hang, sweep.GH_TIMEOUT)
    with sweep.until(time.monotonic() + 1):
        unbounded = sweep.run_bounded(hang, None)
    assert time.monotonic() - started < 45
    assert done.returncode == unbounded.returncode == sweep.TIMED_OUT
    with sweep.until(time.monotonic() - 1):
        late = sweep.run_bounded(["no-such-program-devkit"], None)
    assert late.returncode == sweep.TIMED_OUT and "not started" in late.stderr


def test_until_keeps_the_earlier_deadline_and_restores_the_outer_one():
    assert sweep._until is None
    with sweep.until(100.0):
        with sweep.until(200.0):
            assert sweep._until == 100.0
        with sweep.until(50.0):
            assert sweep._until == 50.0
        with sweep.until(None):
            assert sweep._until == 100.0
        assert sweep._until == 100.0
    assert sweep._until is None


@pytest.mark.parametrize("later", [200.0, 50.0])
def test_until_blocks_that_end_out_of_order_leave_no_deadline_behind(later):
    """Two threads' blocks interleave -- A enters, B enters, A leaves, B leaves -- as
    `test_job_claims`' racing claimers do. Restoring what each saw on entry put A's
    deadline back when B left, and every later test on that worker inherited it: the
    PR gate and the v0.11.87 release run both failed on it (2026-11-11)."""
    first, second = sweep.until(100.0), sweep.until(later)
    first.__enter__()
    second.__enter__()
    assert sweep._until == min(100.0, later)
    first.__exit__(None, None, None)
    assert sweep._until == later, "the block still open keeps its own deadline"
    second.__exit__(None, None, None)
    assert sweep._until is None


def test_until_bounds_a_worker_thread_started_inside_it():
    """The bound is the process's, not the thread's: `fix_visibility` and
    `pr_mergeability` make their `gh` calls from a pool inside a bounded step."""
    with sweep.until(100.0), ThreadPoolExecutor(1) as pool:
        assert pool.submit(lambda: sweep._until).result() == 100.0


@pytest.mark.parametrize("timeout", [None, 30])
def test_a_program_not_on_path_raises_program_missing_naming_it(timeout):
    """`[WinError 2]` named no file, so three fix-pass steps crashed by `git` off PATH
    read as three defects (8fec5e52, 2522950b, b48af335)."""
    with pytest.raises(sweep.ProgramMissing) as raised:
        sweep.run_bounded(["no-such-program-devkit"], timeout)
    assert raised.value.program == "no-such-program-devkit"
    assert isinstance(raised.value, FileNotFoundError), "every older handler still catches it"
    assert "'no-such-program-devkit' could not be started" in str(raised.value)


def test_a_missing_cwd_keeps_its_own_error_not_program_missing(tmp_path):
    """The program resolves, so the file not found is something else."""
    with pytest.raises(OSError) as raised:
        sweep.run_bounded([sys.executable, "-c", "pass"], 30, cwd=tmp_path / "gone")
    assert not isinstance(raised.value, sweep.ProgramMissing)


def test_program_missing_reads_the_path_the_command_ran_with():
    assert sweep.program_missing([sys.executable]) is None
    assert sweep.program_missing(["python-devkit-x"], {"Path": ""}) is not None
    assert sweep.program_missing([]) is None


OPEN_QUOTE = 'C:\\WireGuard";C:\\Warp'


def test_a_quote_left_open_in_path_is_dropped_and_nothing_else_changes():
    env = {"Path": OPEN_QUOTE, "KEPT": 'say "'}
    assert sweep.closed_path(env, windows=True) == {
        "Path": "C:\\WireGuard;C:\\Warp",
        "KEPT": 'say "',
    }
    assert env["Path"] == OPEN_QUOTE, "the caller's own mapping is left alone"


@pytest.mark.parametrize("env", [{"PATH": '"C:\\a;b";C:\\c'}, {"PATH": "C:\\a"}, {}])
def test_a_path_cmd_can_already_search_is_the_callers_own(env):
    assert sweep.closed_path(env, windows=True) is env


def test_off_windows_a_quote_in_path_is_a_character():
    env = {"PATH": '/opt/a"b'}
    assert sweep.closed_path(env, windows=False) is env


def test_an_inherited_path_is_closed_too(monkeypatch):
    monkeypatch.setenv("PATH", OPEN_QUOTE)
    closed = sweep.closed_path(None, windows=True)
    assert closed is not None and closed["PATH"] == "C:\\WireGuard;C:\\Warp"
    monkeypatch.setenv("PATH", "C:\\a")
    assert sweep.closed_path(None, windows=True) is None


FD_STATE = "c28fc6f98a2c44abbbd89d6a3037d0d9_POSIX_FD_STATE"


@pytest.mark.parametrize("inherited", [True, False])
def test_no_command_is_told_which_handles_an_ssh_login_had(monkeypatch, inherited):
    """Under a login over ssh, a check's own `ssh` hung for its whole 300 s (2367be02)."""
    env = {**os.environ, FD_STATE: "AAAAAAICAgA=", "KEPT": "yes"}
    if inherited:
        monkeypatch.setenv(FD_STATE, "AAAAAAICAgA=")
        monkeypatch.setenv("KEPT", "yes")
    given = {} if inherited else {"env": env}
    asks = f"import os; print({FD_STATE!r} in os.environ, os.environ.get('KEPT'))"
    for run in (sweep.run_bounded, sweep.run_to_files):
        assert run([sys.executable, "-c", asks], 60, **given).stdout.split() == ["False", "yes"]
    assert env[FD_STATE], "the caller's own mapping is left alone"


def test_an_ordinary_environment_is_handed_on_as_it_is(monkeypatch):
    monkeypatch.delenv(FD_STATE, raising=False)
    monkeypatch.setenv("PATH", "C:\\a")
    assert sweep.child_env(None) is None
    env = {"PATH": "C:\\a"}
    assert sweep.child_env(env) is env


@pytest.mark.parametrize("timeout", [None, 60])
@pytest.mark.parametrize("inherited", [True, False])
def test_a_shell_command_finds_its_program_past_an_open_quote(monkeypatch, timeout, inherited):
    """Every queued `python ...` on desktop-ml5f3pj failed as "not recognized" (14c6ea90)."""
    entries = [str(Path(sys.executable).parent), 'WireGuard"', os.environ["PATH"]]
    broken = os.pathsep.join(entries)
    if broken.count('"') % 2 == 0:
        broken += '"'
    env = {**os.environ, "PATH": broken}
    if inherited:
        monkeypatch.setenv("PATH", broken)
    given = {"shell": True, **({} if inherited else {"env": env})}
    done = sweep.run_bounded("python --version", timeout, **given)
    assert done.returncode == 0, done.stderr
    if timeout:
        assert sweep.run_to_files("python --version", timeout, **given).returncode == 0


def test_a_bounded_run_returns_what_a_finished_command_said():
    done = sweep.run_bounded([sys.executable, "-c", "print('hi')"], 30)
    assert (done.returncode, done.stdout.strip()) == (0, "hi")


@pytest.mark.parametrize("timeout", [None, 30])
def test_a_bounded_run_keeps_a_callers_flags_beside_no_window(monkeypatch, timeout):
    """`deploy_merged` names a priority class (22615544); passing `creationflags` used
    to raise a duplicate keyword, and it must never drop `NO_WINDOW` either."""
    seen: list[int] = []
    real_popen = subprocess.Popen

    def popen(*args, **kwargs):
        seen.append(kwargs["creationflags"])
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", popen)
    # Zero off Windows, where any non-zero `creationflags` is a ValueError.
    normal = getattr(subprocess, "NORMAL_PRIORITY_CLASS", 0)
    done = sweep.run_bounded([sys.executable, "-c", "pass"], timeout, creationflags=normal)
    assert done.returncode == 0
    assert seen == [normal | sweep.NO_WINDOW]


@pytest.mark.parametrize("timeout", [None, 30])
def test_a_bounded_run_reads_git_s_utf8_whatever_the_locale(monkeypatch, timeout):
    """caff6e06: git and gh write UTF-8, and `text=True` decoded it with the locale's
    codec -- cp1252 on Windows outside UTF-8 mode, which a scheduled job and an
    interactive session both run in. `canonical_history` read the em dash in a committed
    task's detail as mojibake, so the publish took devkit's own change for a live edit.
    A byte no codec maps is replaced, not raised from inside `communicate`."""
    monkeypatch.setattr(subprocess, "_text_encoding", lambda: "cp1252")
    child = "import sys; sys.stdout.buffer.write('a\N{EM DASH}b'.encode() + bytes([255]))"
    done = sweep.run_bounded([sys.executable, "-c", child], timeout)
    assert (done.returncode, done.stdout) == (0, "a\N{EM DASH}b\N{REPLACEMENT CHARACTER}")


def test_git_for_inherits_the_environment_unless_a_push_hands_it_one(tmp_path):
    """`env=` is how the fix pass's clean-merge push skips the pre-push gate; without it
    git runs in the process's own environment, as every other caller expects."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    git = sweep.git_for(tmp_path)
    plain = git("config", "--get", "devkit.probe")
    assert plain.returncode == 1, "nothing set: the process environment carries no config"
    probe = {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "devkit.probe",
        "GIT_CONFIG_VALUE_0": "yes",
    }
    handed = git("config", "--get", "devkit.probe", env={**os.environ, **probe})
    assert (handed.returncode, handed.stdout.strip()) == (0, "yes")


def test_managed_drops_the_excluded_names_and_keeps_the_registry_order(monkeypatch):
    assert sweep.managed(["b", "ref", "a"], frozenset({"ref"})) == ["b", "a"]
    monkeypatch.setattr(sweep, "DEFAULT_EXCLUDE", frozenset({"b"}))
    assert sweep.managed(["b", "a"]) == ["a"]  # the default is read at call time
    assert sweep.managed([]) == []


def test_has_origin_reads_the_origin_url(monkeypatch, tmp_path):
    def answering(code, out):
        return lambda _p: lambda *a: subprocess.CompletedProcess(a, code, out, "")

    monkeypatch.setattr(sweep, "git_for", answering(0, "https://github.com/o/r.git\n"))
    assert sweep.has_origin(tmp_path)
    monkeypatch.setattr(sweep, "git_for", answering(2, ""))
    assert not sweep.has_origin(tmp_path)
    monkeypatch.setattr(sweep, "git_for", answering(0, "\n"))
    assert not sweep.has_origin(tmp_path)
