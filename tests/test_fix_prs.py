"""`scripts/fix-prs.py`: how a session opens, the planned path, and the CLI.

What *counts* as broken lives in `tests/test_broken_pr_menu.py` with the scan; what to
*send* is `tests/test_fix_plan.py`; what the gate *said* is `tests/test_gate_evidence.py`.
What is here is the acting half -- the worktree on a PR's head branch, the fresh branch
for a failure that has none, the tab or the background session -- and `main`, which
wires the four together and is what the task block's one remaining question reaches.

Every decision in the script is a pure function taking the shapes `gh` returns, so this
suite drives those directly and never a network. The ones that spawn take a runner, and
the tests for them assert the argv rather than the effect.

**Patch the module that owns the name.** `fix-prs.py` reaches the menu tier as
`menu.<name>` and the evidence as `gate_evidence.<name>`, so
`monkeypatch.setattr(fix_prs, "scan", ...)` binds nothing the code reads -- the stub goes
in and the real `gh` path runs anyway.
"""

from __future__ import annotations

import datetime as _dt
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from support import REPO_ROOT, load_script

sys.path.insert(0, str(REPO_ROOT / "scripts"))
import agent_models
import agent_worktrees as aw
import fix_ledger
import fix_plan
import fix_trees

# `support.load_script` rather than `_loader.load_by_path`: the latter overwrites
# `sys.modules[name]`, so reaching a module that way would hand this process a second
# copy of one another suite has already loaded -- and it is the one this suite
# monkeypatches. It also costs no `sys.path` bootstrap here, so this file needs no
# file-wide `noqa` to sit under one.
fix_prs = load_script("scripts/fix-prs.py")
menu = load_script("scripts/broken_pr_menu.py")
evidence = fix_prs.gate_evidence
assert fix_prs.fix_plan is fix_plan, "one copy of the plan, or the stubs bind nothing"

NOW = _dt.datetime(2026, 9, 18, 12, 0, tzinfo=_dt.UTC)


def pr(**fields) -> dict:
    """An open, green, mergeable PR, overridden field by field."""
    base = {
        "number": 412,
        "title": "Teach the sweep about labels",
        "headRefName": "agent/sweep-labels-0904",
        "baseRefName": "main",
        "headRefOid": "abc123",
        "updatedAt": "2026-09-04T09:00:00Z",
        "url": "https://github.com/x/y/pull/412",
        "state": "OPEN",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "statusCheckRollup": [{"conclusion": "SUCCESS"}],
    }
    base.update(fields)
    return base


def failure(**fields) -> fix_plan.Failure:
    base: dict[str, Any] = {
        "kind": fix_plan.PR,
        "project": "carameli",
        "number": 412,
        "title": "T",
        "url": "u/412",
        "head": "agent/sweep-labels-0904",
        "base": "main",
        "sha": "abc123",
        "reason": "1 check failing",
        "signature": ("tests/test_x.py::test_y",),
    }
    base.update(fields)
    return fix_plan.Failure(**base)


@pytest.fixture(autouse=True)
def no_evidence_fetch(monkeypatch):
    """The evidence tier is a network; here every PR's evidence is the PR itself."""
    monkeypatch.setattr(evidence, "read_pr", lambda _dir, found, _root: found)


# Kept before the fixture below replaces it, so its own tests reach the real one.
real_provision_tree = fix_trees.provision_tree


@pytest.fixture(autouse=True)
def no_provisioning(monkeypatch):
    """Provisioning is a `uv sync`; the dispatch tests here assert what opens, not that."""
    monkeypatch.setattr(fix_prs, "provision_tree", lambda _tree: [])


@pytest.fixture(autouse=True)
def base_carried(monkeypatch):
    """The base check is a fetch; a dispatch test's tree carries its base unless it says."""
    monkeypatch.setattr(fix_prs, "base_lag", lambda _tree, _base: "")


# --- what the agent is told -------------------------------------------------------


def test_tab_safe_collapses_whitespace_and_leaves_semicolons_to_the_escaper():
    assert fix_prs.tab_safe(" a;\n b  c ") == "a; b c"


# --- the worktree -----------------------------------------------------------------


def fake_git(answers: dict[tuple[str, ...], tuple[int, str]], default=(1, "")):
    """A `git_for`-shaped callable answering from a table keyed by argv.

    Named without the module it comes from, and that is not an oversight:
    `untested_symbols.module_pattern` reads an attribute access on a module's name --
    anywhere in a test file, a docstring included -- as that file joining the module's
    corpus. `gh_for` is monkeypatched all over this suite and tested in none of it, so
    writing the prefix here would retire a real gap from the untested baseline as "now
    covered". That is the exact false negative that function's own docstring is about.
    """

    def git(*args: str):
        code, out = answers.get(tuple(args), default)
        return subprocess.CompletedProcess(list(args), code, stdout=out, stderr="")

    return git


class FakeRun:
    """A `subprocess.run` stand-in that records argv and answers 0."""

    def __init__(self):
        self.calls: list[list[str]] = []

    def __call__(self, argv, **kwargs):
        self.calls.append([str(a) for a in argv])
        return subprocess.CompletedProcess(argv, 0, "", "")

    def git_args(self) -> list[list[str]]:
        """Each git call with `git -C <dir>` stripped, so assertions read as the verb."""
        return [call[3:] for call in self.calls if call[:1] == ["git"]]


def listing(*entries: tuple[str, str]) -> str:
    """`git worktree list --porcelain` output for `(path, branch)` pairs."""
    blocks = [f"worktree {path}\nHEAD 1a2b3c4d\nbranch refs/heads/{on}" for path, on in entries]
    return "\n\n".join(blocks)


def checkout_listing(monkeypatch, tmp_path, *entries: tuple[str, str]) -> Path:
    """A checkout whose `git worktree list --porcelain` answers with `entries`."""
    checkout = tmp_path / "carameli"
    checkout.mkdir(exist_ok=True)
    monkeypatch.setattr(
        fix_prs.sweep,
        "git_for",
        lambda _path: fake_git({("worktree", "list", "--porcelain"): (0, listing(*entries))}),
    )
    return checkout


def test_a_worktree_already_on_that_branch_is_reused_rather_than_cut(monkeypatch, tmp_path):
    """This task's ordinary second click is on a PR whose worktree is still open from the
    first, and two worktrees on one branch is a state git will not hold -- so cutting
    again would fail on the very thing that means "ready"."""
    held = f"{(tmp_path / 'carameli').as_posix()}/.claude/worktrees/x"
    checkout = checkout_listing(monkeypatch, tmp_path, (held, "agent/x"))
    assert fix_trees.existing_tree(checkout, "agent/x") == (Path(held), "")


def test_a_worktree_another_pc_went_on_with_is_no_fixers(monkeypatch, tmp_path):
    """agent-terminal carried its session away, so what stands here is the older copy."""
    held = f"{(tmp_path / 'carameli').as_posix()}/.claude/worktrees/x"
    checkout = checkout_listing(monkeypatch, tmp_path, (held, "agent/x"))
    carried = fix_trees.carried_sessions
    monkeypatch.setattr(carried, "not_for_a_fixer", lambda tree: "away went on")
    tree, refused = fix_trees.existing_tree(checkout, "agent/x")
    assert tree is None and held in refused and "away went on" in refused


@pytest.mark.parametrize("location", ["carameli", "manual", ".worktrees/carameli--x"])
def test_a_branch_held_outside_the_tier_is_refused_with_the_directory_named(
    monkeypatch, tmp_path, location
):
    """Static checkouts, manual trees and unrecognized boxes still need a named refusal."""
    held = (tmp_path / location).as_posix()
    checkout = checkout_listing(monkeypatch, tmp_path, (held, "agent/x"))
    monkeypatch.setattr(fix_prs.worktree, "live_boxes", lambda root: {})
    tree, refused = fix_trees.existing_tree(checkout, "agent/x")
    assert tree is None
    assert held in refused
    assert aw.TIER_SUMMARY in refused


def stray_listing(monkeypatch, tmp_path, stray: dict[tuple[str, ...], tuple[int, str]]):
    """A checkout whose `agent/x` is held by a scratchpad tree answering from `stray`.

    Returns `(checkout, held, calls)`: `calls` is every `(dir, argv)` git was asked.
    """
    checkout = tmp_path / "carameli"
    checkout.mkdir(exist_ok=True)
    held = tmp_path / "scratchpad" / "unwire-carameli"
    calls: list[tuple[str, tuple[str, ...]]] = []
    answers = {
        checkout.name: {
            ("worktree", "list", "--porcelain"): (0, listing((held.as_posix(), "agent/x"))),
            ("worktree", "remove", str(held)): (0, ""),
        },
        held.name: stray,
    }

    def git_for(path):
        inner = fake_git(answers.get(Path(path).name, {}))

        def git(*args):
            calls.append((Path(path).name, args))
            return inner(*args)

        return git

    monkeypatch.setattr(fix_prs.sweep, "git_for", git_for)
    monkeypatch.setattr(fix_prs.worktree, "live_boxes", lambda root: {})
    return checkout, held, calls


CLEAN_AND_PUSHED = {
    ("status", "--porcelain"): (0, ""),
    ("rev-list", "--count", "agent/x@{u}..agent/x"): (0, "0\n"),
}


def test_a_clean_pushed_stray_tree_is_released_so_the_fixer_can_cut_its_own(monkeypatch, tmp_path):
    """A session's scratchpad tree outlives it and holds the PR branch; with nothing in it
    the remote lacks, refusing every later fixer on the directory alone left the PR red."""
    checkout, held, calls = stray_listing(monkeypatch, tmp_path, CLEAN_AND_PUSHED)
    assert fix_trees.existing_tree(checkout, "agent/x") == (None, "")
    assert ("carameli", ("worktree", "remove", str(held))) in calls


@pytest.mark.parametrize(
    "change",
    [
        {("status", "--porcelain"): (0, " M app.py\n")},
        {("status", "--porcelain"): (1, "")},
        {("rev-list", "--count", "agent/x@{u}..agent/x"): (0, "2\n")},
        {("rev-list", "--count", "agent/x@{u}..agent/x"): (128, "")},
    ],
    ids=["dirty", "status-unreadable", "unpushed", "no-upstream"],
)
def test_a_stray_tree_with_work_or_an_unknown_is_refused_not_removed(monkeypatch, tmp_path, change):
    checkout, held, calls = stray_listing(monkeypatch, tmp_path, {**CLEAN_AND_PUSHED, **change})
    tree, refused = fix_trees.existing_tree(checkout, "agent/x")
    assert tree is None
    assert held.as_posix() in refused
    assert not [args for _, args in calls if args[:2] == ("worktree", "remove")]


def test_a_stray_tree_git_will_not_remove_stays_a_refusal(monkeypatch, tmp_path):
    """No `--force`: a directory a live process sits in is Windows' refusal, and it stands."""
    checkout, held, _calls = stray_listing(monkeypatch, tmp_path, CLEAN_AND_PUSHED)
    real = fix_prs.sweep.git_for

    def failing_remove(path):
        git = real(path)
        return lambda *a: fake_git({})(*a) if a[:2] == ("worktree", "remove") else git(*a)

    monkeypatch.setattr(fix_prs.sweep, "git_for", failing_remove)
    tree, refused = fix_trees.existing_tree(checkout, "agent/x")
    assert tree is None
    assert held.as_posix() in refused


def test_a_codex_worktree_on_that_branch_is_reused_too(monkeypatch, tmp_path):
    """The reuse rule is about who cut the tree, not about where it sits. A Codex
    worktree of this checkout is as adoptable as a Claude one -- and refusing it would
    send the reader to "remove that worktree" for a tree the harness put them in."""
    home = tmp_path / ".codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    held = f"{home.as_posix()}/worktrees/2e51/carameli"
    checkout = checkout_listing(monkeypatch, tmp_path, (held, "agent/x"))
    assert fix_trees.existing_tree(checkout, "agent/x") == (Path(held), "")


@pytest.mark.parametrize("agent", ["codex", "claude", "claude-bg"])
def test_a_pr_in_a_live_devkit_box_opens_in_that_box(monkeypatch, tmp_path, agent):
    branch = "agent/auto/devkit-upgrade"
    box = fix_prs.worktree.Box(name="carameli--upgrade", project="carameli", branch=branch)
    held = fix_prs.worktree.box_path(tmp_path, box.name)
    checkout_listing(monkeypatch, tmp_path, (held.as_posix(), branch))
    monkeypatch.setattr(fix_prs.worktree, "live_boxes", lambda root: {box.name: box})
    monkeypatch.setattr(menu, "pr_view", lambda *_: pr(headRefName=branch, mergeable="CONFLICTING"))
    monkeypatch.setattr(fix_prs, "cut_tree", lambda *_: pytest.fail("reuse the existing box"))
    opened = []

    def record(launch, tree, *_a, **_k):
        opened.append((launch.cli, tree))
        return 0

    monkeypatch.setattr(fix_prs.agent_tabs, "open_agent", record)
    monkeypatch.setattr(fix_prs.agent_tabs, "launch_background", record)

    launch = agent_models.Launch(agent)
    assert fix_prs.run_one(menu.Pick("carameli", 412), tmp_path, launch) == 0
    assert opened == [(launch.cli, held)]


@pytest.mark.parametrize("mismatch", ["project", "branch", "path", "missing"])
def test_a_box_must_match_the_checkout_branch_and_worktree(monkeypatch, tmp_path, mismatch):
    held = tmp_path / ".worktrees" / "carameli--upgrade"
    checkout = checkout_listing(monkeypatch, tmp_path, (held.as_posix(), "agent/x"))
    box = fix_prs.worktree.Box(
        name="carameli--other" if mismatch == "path" else held.name,
        project="other" if mismatch == "project" else "carameli",
        branch="agent/other" if mismatch == "branch" else "agent/x",
    )
    monkeypatch.setattr(
        fix_prs.worktree,
        "live_boxes",
        lambda root: {} if mismatch == "missing" else {box.name: box},
    )
    tree, refused = fix_trees.existing_tree(checkout, "agent/x")
    assert tree is None
    assert held.as_posix() in refused


def test_a_branch_nothing_holds_is_neither_a_tree_nor_a_refusal(monkeypatch, tmp_path):
    """The two empties are the case `cut_tree` exists for, and the launch path branches
    on the difference between them."""
    checkout = checkout_listing(monkeypatch, tmp_path, (str(tmp_path / "carameli"), "main"))
    assert fix_trees.existing_tree(checkout, "agent/x") == (None, "")


def test_git_that_cannot_list_the_worktrees_is_a_refusal_not_a_free_cut(monkeypatch, tmp_path):
    """Reading the empty answer as "nothing holds it" would send `cut_tree` at a branch
    that may already be checked out, which is the one thing this lookup exists to stop."""
    checkout = tmp_path / "carameli"
    checkout.mkdir(exist_ok=True)
    monkeypatch.setattr(fix_prs.sweep, "git_for", lambda _path: fake_git({}))
    tree, refused = fix_trees.existing_tree(checkout, "agent/x")
    assert tree is None
    assert refused


def cut_with(monkeypatch, tmp_path, *, local: bool, remote: bool = True):
    """`cut_tree` against a checkout whose refs answer as asked. Returns `(path, run)`."""
    checkout = tmp_path / "carameli"
    (checkout / ".claude" / "worktrees").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        fix_prs.sweep,
        "git_for",
        lambda _path: fake_git(
            {
                ("rev-parse", "--verify", "--quiet", "refs/heads/agent/x"): (0 if local else 1, ""),
                ("rev-parse", "--verify", "--quiet", "refs/remotes/origin/agent/x"): (
                    0 if remote else 1,
                    "",
                ),
            }
        ),
    )
    run = FakeRun()
    return fix_trees.cut_tree(checkout, "agent/x", run), run


def test_a_worktree_is_cut_in_the_tier_tracking_the_prs_own_remote_branch(monkeypatch, tmp_path):
    """The whole point of the task: the upstream is `origin/<head>`, so a bare push from
    the worktree lands where the PR is looking. The fetch first is `create`'s, and here it
    is also what makes the ref check below it mean anything."""
    path, run = cut_with(monkeypatch, tmp_path, local=False)
    fetch, add = run.git_args()
    assert fetch == ["fetch", "--quiet", "origin"]
    assert add == ["worktree", "add", "--track", "-b", "agent/x", str(path), "origin/agent/x"]
    assert path.parts[-3:] == (".claude", "worktrees", "x")


def test_a_branch_this_checkout_already_has_is_not_recreated_from_origin(monkeypatch, tmp_path):
    """It may carry commits no remote has -- a box reaped while its work was open leaves
    exactly that -- and re-cutting it from origin is the one move that discards them."""
    path, run = cut_with(monkeypatch, tmp_path, local=True)
    assert run.git_args()[1] == ["worktree", "add", str(path), "agent/x"]


def test_a_head_branch_origin_no_longer_has_is_reported_before_git_cuts(
    monkeypatch, tmp_path, capsys
):
    """The stale-scan case one layer below the launch path's state check: a fetch that
    found no such ref means there is nothing to cut from, and the message says which
    branch."""
    path, run = cut_with(monkeypatch, tmp_path, local=False, remote=False)
    assert path is None
    assert run.git_args() == [["fetch", "--quiet", "origin"]]
    assert "origin has no branch" in capsys.readouterr().err


def test_a_directory_name_the_tier_already_uses_does_not_collide(monkeypatch, tmp_path):
    """Two PRs whose head branches end in the same segment want two worktrees, and the
    second landing in the first one's directory is what the counter prevents."""
    (tmp_path / "carameli" / ".claude" / "worktrees" / "x").mkdir(parents=True)
    path, _run = cut_with(monkeypatch, tmp_path, local=False)
    assert path.name == "x-2"


def test_cutting_one_lands_where_the_delete_dropdown_scans(monkeypatch, tmp_path):
    """The delete menu has no file behind it -- `agent-worktree.py rows` scans
    `git worktree list --porcelain` when the picker opens and keeps what `aw.nested`
    calls nested. So the only thing that puts a PR's worktree in that list is cutting it
    under the checkout's own `.claude/worktrees/`, which is what this asserts. Cut it
    anywhere else and it is invisible to the dropdown and to its delete row."""
    checkout = tmp_path / "carameli"
    path, run = cut_with(monkeypatch, tmp_path, local=False)
    _fetch, add = run.git_args()
    assert add[:2] == ["worktree", "add"]
    porcelain = f"worktree {path.as_posix()}\nbranch refs/heads/agent/x\n"
    assert aw.nested(checkout, porcelain) == [(path.name, path.as_posix(), "agent/x")]


def test_a_git_refusal_yields_no_worktree_rather_than_a_path(monkeypatch, tmp_path):
    """The launch path turns None into an exit 1; a path to a directory git declined to
    create would turn it into an agent opened in nothing."""
    checkout = tmp_path / "carameli"
    (checkout / ".claude" / "worktrees").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        fix_prs.sweep,
        "git_for",
        lambda _path: fake_git(
            {("rev-parse", "--verify", "--quiet", "refs/remotes/origin/agent/x"): (0, "")}
        ),
    )

    def runner(argv, **kwargs):
        code = 0 if "fetch" in [str(a) for a in argv] else 128
        return subprocess.CompletedProcess(argv, code, "", "already exists")

    assert fix_trees.cut_tree(checkout, "agent/x", runner) is None


# --- provisioning the tree ------------------------------------------------------------


def test_a_tree_with_no_venv_is_provisioned_and_its_notes_returned(tmp_path):
    """PR #398's fixer opened in a reused `claude --worktree` tree with no `.venv`, and
    could run neither the targeted tests nor the linter it was told to run."""
    ran = []
    notes = real_provision_tree(
        tmp_path,
        plan=lambda tree: ("uv sync",),
        run=lambda tree, steps: ran.append((tree, steps)) or (True, ["provisioned: uv"]),
    )
    assert ran == [(tmp_path, ("uv sync",))]
    assert notes == ["provisioned: uv"]


def test_a_tree_that_has_a_venv_is_left_alone(tmp_path):
    """A reused tree may hold a session still working; nothing is reinstalled under it."""
    (tmp_path / ".venv").mkdir()
    assert real_provision_tree(tmp_path, plan=lambda t: pytest.fail("must not plan")) == []


def test_every_tree_gets_its_database_started_installed_or_not(tmp_path):
    """f9ad1eed: a reused tree with a `.venv` is not reinstalled, but its database is
    still started, and an install's notes come first."""
    started = ["started d2-trader's compose service `db`"]
    (tmp_path / ".venv").mkdir()
    assert (
        real_provision_tree(
            tmp_path, plan=lambda t: pytest.fail("must not plan"), database=lambda t: started
        )
        == started
    )
    bare = tmp_path / "bare"
    bare.mkdir()
    notes = real_provision_tree(
        bare,
        plan=lambda tree: ("uv sync",),
        run=lambda tree, steps: (True, ["provisioned: uv"]),
        database=lambda t: started,
    )
    assert notes == ["provisioned: uv", *started]


def test_a_venv_without_the_pytest_its_project_names_is_provisioned(tmp_path):
    """2ca551a4: a bare `uv run pytest` builds a `.venv` without the dev extra, and the
    fixer that reused the tree spent its first turns on `uv sync`."""
    (tmp_path / ".venv").mkdir()
    (tmp_path / "pyproject.toml").write_text(
        '[project.optional-dependencies]\ndev = ["pytest"]\n', encoding="utf-8"
    )
    assert fix_trees.venv_lacks_pytest(tmp_path)
    ran = []
    real_provision_tree(
        tmp_path, plan=lambda t: ("uv sync",), run=lambda t, s: ran.append(s) or (True, [])
    )
    assert ran == [("uv sync",)]


@pytest.mark.parametrize("script", fix_trees.PYTEST_SCRIPTS)
def test_a_venv_holding_pytest_is_left_alone(tmp_path, script):
    (tmp_path / ".venv" / script).parent.mkdir(parents=True)
    (tmp_path / ".venv" / script).write_bytes(b"")
    (tmp_path / "requirements-dev.txt").write_text("pytest\n", encoding="utf-8")
    assert not fix_trees.venv_lacks_pytest(tmp_path)
    assert real_provision_tree(tmp_path, plan=lambda t: pytest.fail("must not plan")) == []


def test_a_project_that_names_no_pytest_is_not_judged_by_it(tmp_path):
    (tmp_path / ".venv").mkdir()
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "x"\n', encoding="utf-8")
    assert not fix_trees.venv_lacks_pytest(tmp_path)


def test_a_borrowed_venv_is_the_checkouts_to_sync(tmp_path, monkeypatch):
    """A `.venv` linked to the checkout's would be installed into through the link."""
    (tmp_path / ".venv").mkdir()
    (tmp_path / "pyproject.toml").write_text('dev = ["pytest"]\n', encoding="utf-8")
    monkeypatch.setattr(fix_trees.worktree_env, "borrowed", lambda path: tmp_path / "home")
    assert not fix_trees.venv_lacks_pytest(tmp_path)


def test_a_tree_with_a_venv_and_an_empty_node_modules_is_provisioned(tmp_path):
    """fcf111b9: the `.venv` says nothing about the frontend tier, and a roguelike tree
    with an empty `node_modules` could not start `vite`."""
    (tmp_path / ".venv").mkdir()
    (tmp_path / "node_modules").mkdir()
    (tmp_path / ".devkit.toml").write_text(
        '[frontend]\nenabled = true\ndir = "."\n', encoding="utf-8"
    )
    ran = []
    real_provision_tree(
        tmp_path, plan=lambda t: ("npm ci",), run=lambda t, s: ran.append(s) or (True, [])
    )
    assert ran == [("npm ci",)]
    (tmp_path / "node_modules" / ".package-lock.json").write_text("{}", encoding="utf-8")
    assert real_provision_tree(tmp_path, plan=lambda t: pytest.fail("must not plan")) == []


def test_a_project_with_nothing_to_install_runs_nothing(tmp_path):
    assert real_provision_tree(tmp_path, plan=lambda t: (), run=lambda *a: pytest.fail("ran")) == []


def test_a_failed_install_is_a_note_not_a_refusal(tmp_path):
    notes = real_provision_tree(
        tmp_path, plan=lambda t: ("uv sync",), run=lambda *a: (False, ["[warn] provision: x"])
    )
    assert notes == ["[warn] provision: x"]


def test_a_cache_this_process_cannot_open_is_named_with_its_way_round(tmp_path):
    """cadb6ba8: an elevated pytest run leaves `.pytest_cache` owner-only to
    Administrators, which the unelevated pass can neither open nor rename."""

    def refused(path):
        raise PermissionError(5, "Access is denied", str(path))

    assert fix_trees.locked_caches(tmp_path, opener=refused) == {
        ".pytest_cache": "PYTEST_ADDOPTS=-p no:cacheprovider"
    }


def test_a_missing_or_readable_cache_is_not_locked(tmp_path):
    assert fix_trees.locked_caches(tmp_path) == {}
    (tmp_path / ".pytest_cache").mkdir()
    assert fix_trees.locked_caches(tmp_path) == {}


def test_any_other_failure_to_open_a_cache_is_not_called_locked(tmp_path):
    """Only a refusal is the elevated leftover; a file where the directory would be, or
    a path too long, is pytest's to report in its own words."""

    def broken(path):
        raise NotADirectoryError(20, "Not a directory", str(path))

    assert fix_trees.locked_caches(tmp_path, opener=broken) == {}


def test_a_reused_trees_locked_caches_reach_its_fixers_prompt(monkeypatch, root):
    monkeypatch.setattr(fix_prs, "existing_tree", lambda *a: (root / "carameli" / "t", ""))
    monkeypatch.setattr(fix_prs, "refresh_head", lambda *a: "")
    monkeypatch.setattr(evidence, "place", lambda *a, **k: None)
    locked = {".pytest_cache": "PYTEST_ADDOPTS=-p no:cacheprovider"}
    monkeypatch.setattr(fix_prs, "locked_caches", lambda tree: locked)
    opened = capture_sessions(monkeypatch)
    assert fix_prs.dispatch_pr(failure(), root, agent_models.Launch("claude")) == 0
    made = fix_trees.provenance(root / "carameli" / "t")
    notes = fix_prs.fix_prompts.TreeNotes(locked=locked, made=made)
    expected = fix_prs.fix_prompts.pr_prompt(failure(), notes)
    assert opened[0]["prompt"] == fix_prs.tab_safe(expected)


def test_a_conflicted_prs_resolver_is_told_of_an_earlier_squash_it_still_carries(monkeypatch, root):
    """6c10216b: only a conflict is asked, and its prompt carries the finding."""
    asked = []
    monkeypatch.setattr(fix_prs, "existing_tree", lambda *a: (root / "carameli" / "t", ""))
    monkeypatch.setattr(fix_prs, "refresh_head", lambda *a: "")
    monkeypatch.setattr(evidence, "place", lambda *a, **k: None)
    monkeypatch.setattr(fix_prs, "locked_caches", lambda tree: {})
    monkeypatch.setattr(
        fix_prs,
        "squashed_base",
        lambda tree, base: asked.append(base) or "#96 (head a, squashed as b)",
    )
    opened = capture_sessions(monkeypatch)
    conflicted = failure(signature=(fix_plan.CONFLICT,))
    assert fix_prs.dispatch_pr(conflicted, root, agent_models.Launch("claude")) == 0
    assert asked == [conflicted.base]
    assert "PR #96 (head a, squashed as b) as one commit" in opened[0]["prompt"]
    assert fix_prs.dispatch_pr(failure(), root, agent_models.Launch("claude")) == 0
    assert asked == [conflicted.base], "a red PR merges nothing, so nothing is asked"


def _git_answers(ancestors: dict[tuple[str, str], int]):
    """A `git_for` whose `merge-base --is-ancestor A B` exits `ancestors[(A, B)]` (128
    for a commit it does not know), and every other call exits 0."""

    def git_for(_tree):
        def git(*args):
            code = (
                ancestors.get(args[2:4], 128) if args[:2] == ("merge-base", "--is-ancestor") else 0
            )
            return subprocess.CompletedProcess(args, code, "", "")

        return git

    return git_for


def _merged(*rows, code=0):
    return lambda _tree: lambda *args: subprocess.CompletedProcess(args, code, json.dumps(rows), "")


def test_squashed_base_names_a_pr_the_branch_carries_but_the_base_holds_only_as_a_squash():
    squashed = {"number": 96, "headRefOid": "aaaaaaa1", "mergeCommit": {"oid": "bbbbbbb2"}}
    merged = {"number": 95, "headRefOid": "ccccccc3", "mergeCommit": {"oid": "ddddddd4"}}
    other = {"number": 94, "headRefOid": "eeeeeee5", "mergeCommit": {"oid": "fffffff6"}}
    ancestry = {
        ("aaaaaaa1", "HEAD"): 0,
        ("aaaaaaa1", "origin/main"): 1,
        # A real merge: its head is in the base too, so the merge base is right.
        ("ccccccc3", "HEAD"): 0,
        ("ccccccc3", "origin/main"): 0,
        # A PR from some other branch: not carried here.
        ("eeeeeee5", "HEAD"): 1,
    }
    git_for = _git_answers(ancestry)
    found = fix_trees.squashed_base(Path("t"), "main", git_for, _merged(other, merged, squashed))
    assert found == "#96 (head aaaaaaa, squashed as bbbbbbb)"
    assert fix_trees.squashed_base(Path("t"), "main", git_for, _merged(other, merged)) == ""


def test_squashed_base_is_silent_when_gh_cannot_say():
    git_for = _git_answers({})
    assert fix_trees.squashed_base(Path("t"), "main", git_for, _merged(code=1)) == ""

    def garbled(_tree):
        return lambda *a: subprocess.CompletedProcess(a, 0, "not json", "")

    assert fix_trees.squashed_base(Path("t"), "main", git_for, garbled) == ""
    unmerged = {"number": 9, "headRefOid": "a", "mergeCommit": None}
    assert fix_trees.squashed_base(Path("t"), "main", git_for, _merged(unmerged)) == ""


def test_a_reused_tree_says_who_made_it_before_the_stamp_makes_it_the_passs(monkeypatch, root):
    """df43b14e: two devkit sessions each spent about eight calls proving the tree they
    were sent into was an operator's elevated `claude --worktree`, not the dispatcher's."""
    tree = root / "carameli" / "t"
    (tree / "logs").mkdir(parents=True)
    monkeypatch.setattr(fix_prs, "existing_tree", lambda *a: (tree, ""))
    monkeypatch.setattr(fix_prs, "refresh_head", lambda *a: "")
    monkeypatch.setattr(evidence, "place", lambda *a, **k: None)
    monkeypatch.setattr(fix_prs, "provenance", lambda t: fix_trees.provenance(t, lambda p: ""))
    opened = capture_sessions(monkeypatch)
    assert fix_prs.dispatch_pr(failure(), root, agent_models.Launch("claude"), key="k") == 0
    assert "a session a person started made it" in opened[0]["prompt"]
    assert fix_prs.fix_reports.read_stamp(tree), "stamped after it was read"


def test_provenance_names_the_pass_a_person_and_an_elevated_owner(tmp_path):
    person = fix_trees.provenance(tmp_path, owner=lambda p: "S-1-5-21-1-2-3-1001")
    assert "a session a person started made it" in person and "elevated" not in person
    elevated = fix_trees.provenance(tmp_path, owner=lambda p: fix_trees.ADMINISTRATORS_SID)
    assert "elevated: the Administrators group owns it" in elevated
    (tmp_path / fix_prs.fix_reports.ORIGIN_FILE).parent.mkdir(parents=True)
    (tmp_path / fix_prs.fix_reports.ORIGIN_FILE).write_text("fix-pass\n", encoding="utf-8")
    assert "the fix pass cut it for an earlier fixer" in fix_trees.provenance(
        tmp_path, owner=lambda p: ""
    )
    for text in (person, elevated):
        assert "spend no turns on who made it" in text
        assert "'" not in text and '"' not in text and "`" not in text, "it crosses wt"


def test_owner_sid_reads_this_machines_owner_or_nothing(tmp_path):
    """Off Windows there is no SID to read; on it, a tree this process made is its own."""
    sid = fix_trees.owner_sid(tmp_path)
    if sys.platform == "win32":
        assert sid.startswith("S-1-5-")
    else:
        assert sid == ""
    assert fix_trees.owner_sid(tmp_path / "missing") == ""


def test_both_dispatch_paths_provision_the_tree_before_the_session_opens(monkeypatch, root):
    tree = root / "carameli" / ".claude" / "worktrees" / "x"
    order = []
    monkeypatch.setattr(fix_prs, "provision_tree", lambda t: order.append(("provision", t)) or [])
    monkeypatch.setattr(
        fix_prs,
        "open_session",
        lambda launch, t, *a, **k: order.append(("open", t)) or 0,
    )
    monkeypatch.setattr(fix_prs, "existing_tree", lambda *a: (tree, ""))
    monkeypatch.setattr(fix_prs, "refresh_head", lambda *a: "")
    monkeypatch.setattr(evidence, "place", lambda *a, **k: None)
    assert fix_prs.dispatch_pr(failure(), root, agent_models.Launch("claude")) == 0
    monkeypatch.setattr(fix_prs, "cut_fresh_tree", lambda *a: (tree, "agent/fix-nightly"))
    nightly = fix_plan.Decision(fix_plan.DISPATCH, "a nightly", (failure(kind=fix_plan.NIGHTLY),))
    assert fix_prs.dispatch_fresh(nightly, root, agent_models.Launch("claude")) == 0
    assert order == [("provision", tree), ("open", tree)] * 2


# --- a fresh branch, for a failure that has none ---------------------------------------


def test_an_upstream_fix_is_named_for_the_failing_test_under_the_agent_prefix():
    sig = (
        "scripts/hooks/tests/test_untested_symbols.py::test_every_public_symbol_is_named_by_a_test",
    )
    decision = fix_plan.Decision(fix_plan.UPSTREAM, "n", (failure(signature=sig),))
    branch = fix_prs.fix_branch(decision, NOW)
    assert branch.startswith(fix_prs.tb.BRANCH_PREFIX + "fix-test-every-public")
    assert branch.endswith("-0918")


def test_a_nightly_fix_is_named_for_the_workflow_and_this_pc(monkeypatch):
    monkeypatch.setenv("DEVKIT_HOST", "DESKTOP-ML5F3PJ")
    nightly = failure(kind=fix_plan.NIGHTLY, workflow="Nightly", head="")
    decision = fix_plan.Decision(fix_plan.DISPATCH, "n", (nightly,))
    assert fix_prs.fix_branch(decision, NOW) == "agent/fix-nightly-ml5f3pj-0918"


def test_an_upstream_fix_with_no_test_id_is_named_for_the_workflow(monkeypatch):
    monkeypatch.setenv("DEVKIT_HOST", "alex-pc")
    red = failure(kind=fix_plan.BRANCH, workflow="PR Gate", head="", signature=("Drift",))
    decision = fix_plan.Decision(fix_plan.UPSTREAM, "n", (red,))
    assert fix_prs.fix_branch(decision, NOW) == "agent/fix-pr-gate-alex-pc-0918"


def test_two_pcs_never_cut_one_branch_name_and_a_carry_keeps_the_pc(monkeypatch):
    """0be89a3f: two PCs each had a `fix-harness-ledger-1224-24`, neither pushed. The
    other's merged as #1280 and settled the group this one's unshipped fix was for."""
    red = failure(kind=fix_plan.BRANCH, workflow="harness-ledger", head="", signature=())
    decision = fix_plan.Decision(fix_plan.UPSTREAM, "n", (red,))
    names = []
    for host in ("desktop-ml5f3pj", "desktop-900mt6f"):
        monkeypatch.setenv("DEVKIT_HOST", host)
        names.append(fix_prs.fix_branch(decision, NOW))
    assert len(set(names)) == 2
    stem = fix_trees.ship_intent.branch_stem(f"{names[0]}-24")
    assert stem == names[0]


def fresh_with(monkeypatch, tmp_path, taken: tuple[str, ...] = (), merged: tuple[str, ...] = ()):
    """`cut_fresh_tree` over a checkout whose refs in the branch's family are `taken`,
    each spelled as `for-each-ref --format=%(refname:short)` prints it, and whose
    origin has merged a PR from each name in `merged`."""
    monkeypatch.setattr(
        fix_trees.worktree, "retired_branch_probe", lambda _path: lambda name: name in merged
    )
    checkout = tmp_path / "carameli"
    (checkout / ".claude" / "worktrees").mkdir(parents=True, exist_ok=True)
    stem = "agent/fix-nightly-0918"
    refs = ("for-each-ref", "--format=%(refname:short)")
    patterns = (f"refs/heads/{stem}*", f"refs/remotes/origin/{stem}*")
    monkeypatch.setattr(
        fix_prs.sweep,
        "git_for",
        lambda _path: fake_git({(*refs, *patterns): (0, "".join(f"{n}\n" for n in taken))}),
    )
    run = FakeRun()
    return fix_trees.cut_fresh_tree(checkout, stem, "main", run), run


def test_a_fresh_branch_is_cut_off_the_default_branch_after_a_fetch(monkeypatch, tmp_path):
    (path, branch), run = fresh_with(monkeypatch, tmp_path)
    fetch, add = run.git_args()
    assert fetch == ["fetch", "--quiet", "origin"]
    assert add == ["worktree", "add", "--no-track", "-b", branch, str(path), "origin/main"]
    assert branch == "agent/fix-nightly-0918"
    assert path.parts[-3:] == (".claude", "worktrees", "fix-nightly-0918")


def test_a_branch_the_checkout_already_has_gets_a_counter(monkeypatch, tmp_path):
    """Two clicks on two nightlies of one project on one day want two branches."""
    (path, branch), _run = fresh_with(
        monkeypatch, tmp_path, taken=("agent/fix-nightly-0918", "agent/fix-nightly-0918-2")
    )
    assert branch == "agent/fix-nightly-0918-3"
    assert path.name == "fix-nightly-0918-3"


def test_a_name_only_origin_still_holds_is_not_cut_again(monkeypatch, tmp_path):
    """The reaper deletes a merged tree's local branch and leaves origin's. Probing only
    `refs/heads` cut `agent/fix-harness-ledger-1009` a second time, the head of #589,
    merged that morning: its fixer worked a whole session on a retired name the commit
    then had to carry off it."""
    (_path, branch), _run = fresh_with(
        monkeypatch, tmp_path, taken=("origin/agent/fix-nightly-0918", "agent/fix-nightly-0918-2")
    )
    assert branch == "agent/fix-nightly-0918-3"


def test_a_gap_in_the_family_is_not_refilled(monkeypatch, tmp_path):
    """A missing `-N` below the highest is usually a merged branch whose refs were
    deleted, which the branch policy still refuses: count on from the top."""
    (_path, branch), _run = fresh_with(
        monkeypatch,
        tmp_path,
        taken=("origin/agent/fix-nightly-0918-2", "origin/agent/fix-nightly-0918-8"),
    )
    assert branch == "agent/fix-nightly-0918-9"


def test_a_name_another_pc_merged_and_deleted_is_not_cut_again(monkeypatch, tmp_path):
    """Another PC's fixer branch merged and GitHub deleted it before this checkout ever
    fetched it, so no ref here names it: this PC cut `agent/fix-harness-ledger-1219-12`,
    the head of merged #1165, a second time (ledger group 7aef2a5e)."""
    (path, branch), _run = fresh_with(
        monkeypatch,
        tmp_path,
        taken=("origin/agent/fix-nightly-0918-2",),
        merged=("agent/fix-nightly-0918-3", "agent/fix-nightly-0918-4"),
    )
    assert branch == "agent/fix-nightly-0918-5"
    assert path.name == "fix-nightly-0918-5"


def test_a_merged_bare_stem_gets_a_counter(monkeypatch, tmp_path):
    (_path, branch), _run = fresh_with(monkeypatch, tmp_path, merged=("agent/fix-nightly-0918",))
    assert branch == "agent/fix-nightly-0918-2"


def test_a_probe_that_raises_leaves_the_name_to_the_commit_policy():
    """Fails open, as `worktree._unretired_branch` does: an outage must not stop a cut."""

    def broken(_name):
        raise OSError("gh unreachable")

    assert fix_trees._free_name("agent/x-0918", set(), broken) == "agent/x-0918"


def test_a_probe_that_calls_every_name_merged_gives_up_after_its_attempts():
    name = fix_trees._free_name("agent/x-0918", set(), lambda _name: True)
    assert name == f"agent/x-0918-{fix_trees.worktree.MAX_RETIRED_ATTEMPTS + 1}"


def test_no_probe_keeps_the_ref_count():
    assert fix_trees._free_name("agent/x-0918", {"agent/x-0918"}, None) == "agent/x-0918-2"


def test_a_git_refusal_on_a_fresh_branch_names_the_branch(monkeypatch, tmp_path):
    checkout = tmp_path / "carameli"
    (checkout / ".claude" / "worktrees").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(fix_prs.sweep, "git_for", lambda _path: fake_git({}))
    monkeypatch.setattr(fix_trees.worktree, "retired_branch_probe", lambda _path: None)

    def runner(argv, **kwargs):
        code = 0 if "fetch" in [str(a) for a in argv] else 128
        return subprocess.CompletedProcess(argv, code, "", "nope")

    assert fix_trees.cut_fresh_tree(checkout, "agent/fix-x", "main", runner) == (
        None,
        "agent/fix-x",
    )


@pytest.fixture
def slow_checkout(tmp_path):
    """A real checkout with an `origin` and a `post-checkout` hook that outlasts any test,
    as a stalled `uv sync` did inside `git worktree add` (84dad81f)."""
    origin, checkout = tmp_path / "origin", tmp_path / "carameli"

    def git(where, *args):
        who = ("-c", "user.name=t", "-c", "user.email=t@t")
        subprocess.run(["git", "-C", str(where), *who, *args], check=True, capture_output=True)

    subprocess.run(["git", "init", "-q", "-b", "main", str(origin)], check=True)
    git(origin, "commit", "-q", "--allow-empty", "-m", "x")
    git(origin, "branch", "agent/x")
    subprocess.run(["git", "clone", "-q", str(origin), str(checkout)], check=True)
    hooks = checkout / ".git" / "test-hooks"
    hooks.mkdir()
    hook = hooks / "post-checkout"
    hook.write_text("#!/bin/sh\nsleep 60\n", encoding="utf-8", newline="\n")
    hook.chmod(0o755)
    git(checkout, "config", "core.hooksPath", str(hooks))
    return checkout


@pytest.mark.parametrize("fresh", [True, False])
def test_a_cut_still_in_its_checkout_hook_at_the_deadline_is_ended_and_cleared(
    slow_checkout, monkeypatch, fresh
):
    """The default runner, so every caller that names none ends by its step's deadline
    too. Left behind, a PR's half-made tree would be the one the next fixer opened in."""
    monkeypatch.setattr(fix_trees.worktree, "retired_branch_probe", lambda _path: None)
    started = time.monotonic()
    with fix_trees.sweep.until(time.monotonic() + 8):
        if fresh:
            cut = fix_trees.cut_fresh_tree(slow_checkout, "agent/fix-x-1227", "main")[0]
        else:
            cut = fix_trees.cut_tree(slow_checkout, "agent/x")
    assert cut is None and time.monotonic() - started < 50
    git = fix_trees.sweep.git_for(slow_checkout)
    listed = git("worktree", "list", "--porcelain").stdout
    assert listed.count("worktree ") == 1, listed
    assert not list((slow_checkout / ".claude" / "worktrees").glob("*"))
    assert not git("branch", "--list", "agent/fix-x-1227").stdout.strip()


def test_a_cut_that_will_not_go_says_so_and_keeps_its_branch(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(fix_trees.disposable_tree, "destroy", lambda *_a: "could not remove it")
    monkeypatch.setattr(fix_trees.sweep, "run_to_files", lambda *_a: pytest.fail("branch gone"))
    fix_trees.discard_cut(tmp_path, tmp_path / "tree", "agent/x")
    assert "could not remove it" in capsys.readouterr().err


# --- opening the session ----------------------------------------------------------


def test_the_three_modes_map_to_two_clis_and_two_ways_of_opening():
    """Codex has no background session, so there is deliberately no `codex-bg`."""
    assert fix_prs.AGENT_MODES["claude"] == ("claude", fix_prs.TAB)
    assert fix_prs.AGENT_MODES["claude-bg"] == ("claude", fix_prs.BACKGROUND)
    assert fix_prs.AGENT_MODES["codex"] == ("codex", fix_prs.TAB)
    assert "codex-bg" not in fix_prs.AGENT_MODES


def test_open_session_is_the_one_place_a_mode_becomes_a_tab_or_a_background(monkeypatch, tmp_path):
    opened = []
    monkeypatch.setattr(
        fix_prs.agent_tabs,
        "open_agent",
        lambda launch, tree, branch, run, **k: opened.append(("tab", launch.cli, k["title"])) or 0,
    )
    monkeypatch.setattr(
        fix_prs.agent_tabs,
        "launch_background",
        lambda launch, tree, prompt, off, run: opened.append(("bg", launch.cli, prompt)) or 0,
    )
    fix_prs.open_session(agent_models.Launch("codex"), tmp_path, "agent/x", "p", "t")
    fix_prs.open_session(agent_models.Launch("claude-bg"), tmp_path, "agent/x", "p", "t")
    assert opened == [("tab", "codex", "t"), ("bg", "claude", "p")]


def test_open_session_names_the_other_sessions_at_work(monkeypatch, tmp_path):
    """6e6db16e: two sessions worked one failure, and neither prompt named the other."""
    sent = []
    monkeypatch.setattr(
        fix_prs.agent_tabs, "launch_background", lambda *a, **k: sent.append(a[2]) or 0
    )
    other = [(tmp_path / "fix-ledger-3", "agent/fix-ledger-3")]
    monkeypatch.setattr(fix_prs.task_trees, "at_work", lambda *a: other)
    fix_prs.open_session(agent_models.Launch("claude-bg"), tmp_path, "agent/x", "Go.", "t")
    assert "fix-ledger-3 (agent/fix-ledger-3)" in sent[0]


def test_open_session_tells_a_tree_whose_runner_runs_the_suite_bare_so(monkeypatch, tmp_path):
    """028caaaf: the conditional runner sentence reached carameli's fixer unchanged and it
    ran the whole suite; the one place every prompt passes says it as that tree's fact."""
    sent = []
    monkeypatch.setattr(
        fix_prs.agent_tabs,
        "launch_background",
        lambda launch, tree, prompt, off, run: sent.append(prompt) or 0,
    )
    prompt = fix_prs.tab_safe(fix_prs.fix_prompts.pr_prompt(failure()))
    runner = tmp_path / "scripts" / "run-tests.py"
    runner.parent.mkdir()
    (tmp_path / fix_prs.fix_prompts.HOT_BUDGET).write_text("x", encoding="utf-8")
    runner.write_text("subprocess.run(['pytest'])\n", encoding="utf-8")
    fix_prs.open_session(agent_models.Launch("claude-bg"), tmp_path, "agent/x", prompt, "t")
    runner.write_text('parser.add_argument("--all")\n', encoding="utf-8")
    fix_prs.open_session(agent_models.Launch("claude-bg"), tmp_path, "agent/x", prompt, "t")
    assert "runs the whole suite, so never run it bare" in sent[0]
    assert sent[1] == prompt
    # 954a0ee5: devkit's own ratchet, in a project that has never had it.
    (tmp_path / fix_prs.fix_prompts.HOT_BUDGET).unlink()
    fix_prs.open_session(agent_models.Launch("claude-bg"), tmp_path, "agent/x", prompt, "t")
    assert "hot-budget" in prompt and "hot-budget" not in sent[2]


def test_open_session_names_the_ship_reference_the_tree_holds(monkeypatch, tmp_path):
    """b9dc71cd: tvshell, on v0.11.99, had no `.claude/ship-intent.md` to read."""
    sent = []
    monkeypatch.setattr(
        fix_prs.agent_tabs,
        "launch_background",
        lambda launch, tree, prompt, off, run: sent.append(prompt) or 0,
    )
    prompt = fix_prs.tab_safe(fix_prs.fix_prompts.pr_prompt(failure()))
    new, old = fix_prs.fix_prompts.SHIP_INTENT_DOC, fix_prs.fix_prompts.OLD_SHIP_DOC

    def send():
        fix_prs.open_session(agent_models.Launch("claude-bg"), tmp_path, "agent/x", prompt, "t")
        return sent[-1]

    assert new in send(), "neither file: nothing better to name"
    for doc in (old, new):
        (tmp_path / doc).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / doc).write_text("x", encoding="utf-8")
        assert doc in send()
        assert (new if doc == old else old) not in sent[-1]


def test_the_model_and_effort_reach_both_modes_and_neither_invents_a_default(monkeypatch, tmp_path):
    """One pick, two ways of opening, the same flags -- and nothing when nothing was picked.

    The background mode and the tab have to hand the agent the same words for a report
    about one to say anything about the other, and that now covers the model as well as
    the prompt. The empty case is the other half and is the one a regression would reach
    first: a session opened with no pick must carry no `--model` at all, because passing
    the configured value and passing nothing are different things the moment the
    configuration changes between the click and the spawn.
    """
    seen: dict = {}
    monkeypatch.setattr(
        fix_prs.agent_tabs,
        "open_agent",
        lambda launch, tree, branch, run, **_k: seen.update(tab=launch) or 0,
    )
    monkeypatch.setattr(
        fix_prs.agent_tabs,
        "launch_background",
        lambda launch, tree, prompt, off, run: seen.update(bg=launch) or 0,
    )
    flags = ["--model", "claude-opus-5", "--effort", "max"]
    for mode in ("claude", "claude-bg"):
        chosen = agent_models.Launch.parse(mode, "claude:claude-opus-5", "max")
        fix_prs.open_session(chosen, tmp_path, "agent/x", "p", "t")
    assert seen["tab"].flags() == flags and seen["bg"].flags() == flags

    fix_prs.open_session(agent_models.Launch("claude"), tmp_path, "agent/x", "p", "t")
    assert seen["tab"].flags() == []


# --- one PR, by hand ----------------------------------------------------------------


def run_one_with(monkeypatch, tmp_path, view: dict, mode: str = "claude", then: dict | None = None):
    """`run_one` with every subprocess replaced. Returns `(code, opened)`.

    `then` is what a second reading of the PR answers, which only an unresolved `view`
    ever asks for -- see the re-ask on the launch path.
    """
    (tmp_path / "carameli").mkdir(exist_ok=True)
    root = tmp_path / "w"
    root.mkdir(exist_ok=True)
    opened: dict = {}
    answers = iter([view] if then is None else [view, then])
    monkeypatch.setattr(menu, "pr_view", lambda _dir, _n: next(answers, view))
    monkeypatch.setattr(fix_prs, "existing_tree", lambda *a, **k: (None, ""))
    monkeypatch.setattr(fix_prs, "cut_tree", lambda *a, **k: Path("/trees/x"))
    monkeypatch.setattr(
        fix_prs.agent_tabs,
        "open_agent",
        lambda *args, **kwargs: opened.update(args=args, kwargs=kwargs) or 0,
    )
    monkeypatch.setattr(
        fix_prs.agent_tabs, "launch_background", lambda *args, **kwargs: opened.update(bg=args) or 0
    )
    (tmp_path / "w" / "carameli").mkdir(exist_ok=True)
    code = fix_prs.run_one(menu.Pick("carameli", 412), root, agent_models.Launch(mode))
    return code, opened


def test_a_pr_that_went_green_since_the_scan_is_reported_not_given_a_worktree(
    monkeypatch, tmp_path, capsys
):
    """Reporting good news as a failure would put a red icon and a toast on a PR that
    fixed itself."""
    code, opened = run_one_with(monkeypatch, tmp_path, pr())
    assert code == 0
    assert not opened
    assert "nothing to do" in capsys.readouterr().out


@pytest.mark.parametrize("state", ["CLOSED", "MERGED"])
def test_a_pr_that_left_the_open_set_since_the_scan_gets_no_worktree(
    monkeypatch, tmp_path, capsys, state
):
    """The failure this was written for: a red PR was closed between the scan and the
    click, GitHub deleted its head branch on the way out, and the cut refused a branch
    `origin` no longer has -- an exit 1 and a message about worktrees for what is a stale
    row. A closed PR is still `red` to `broken_reason`, which only ever sees open ones
    from the scan, so the state is checked before it."""
    view = pr(state=state, statusCheckRollup=[{"conclusion": "FAILURE"}])
    code, opened = run_one_with(monkeypatch, tmp_path, view)
    assert code == 0
    assert not opened
    assert "nothing to do" in capsys.readouterr().out


def test_a_pr_view_without_a_state_is_treated_as_open(monkeypatch, tmp_path):
    """`state` missing is `gh` answering a shape this asked for and did not get; the
    scan already filtered to open PRs, so the safe reading is to carry on rather than
    to swallow every pick on the day the field is renamed."""
    view = pr(statusCheckRollup=[{"conclusion": "FAILURE"}])
    view.pop("state")
    code, opened = run_one_with(monkeypatch, tmp_path, view)
    assert code == 0
    assert opened


def test_a_pr_turned_draft_since_the_scan_gets_no_worktree(monkeypatch, tmp_path, capsys):
    """`isDraft` is in the view fields for the same reason as `state`: `broken_reason`
    already excludes drafts, and could not while the field it reads was never asked for."""
    view = pr(isDraft=True, statusCheckRollup=[{"conclusion": "FAILURE"}])
    code, opened = run_one_with(monkeypatch, tmp_path, view)
    assert code == 0
    assert not opened
    assert "nothing to do" in capsys.readouterr().out


def test_the_view_asks_for_every_field_the_launch_path_reads():
    """A field the launch path branches on and `PR_VIEW_FIELDS` omits is always absent,
    which is indistinguishable from the harmless value -- how the closed-PR bug survived.
    `headRefOid` and `baseRefName` are the plan's: the commit the evidence is read at and
    the branch the fix merges into."""
    asked = set(menu.PR_VIEW_FIELDS.split(","))
    needed = {"state", "isDraft", "mergeable", "statusCheckRollup", "headRefName"}
    assert needed | {"headRefOid", "baseRefName"} <= asked
    assert {"headRefOid", "baseRefName"} <= set(menu.PR_LIST_FIELDS.split(","))


@pytest.mark.parametrize("mergeable", ["CONFLICTING", "UNKNOWN"])
def test_a_broken_pr_opens_a_tab_titled_for_the_pr_with_the_planned_prompt(
    monkeypatch, tmp_path, mergeable
):
    """Several tabs can be open at once on branches that all begin `agent/`. The prompt
    is the plan's, not a second spelling: `--picks` is the planned path minus the plan."""
    code, opened = run_one_with(
        monkeypatch, tmp_path, pr(mergeable=mergeable, mergeStateStatus="DIRTY")
    )
    assert code == 0
    assert opened["kwargs"]["title"] == "carameli #412"
    assert "#412" in opened["kwargs"]["prompt"]
    assert "No artifact came down" in opened["kwargs"]["prompt"], "nothing was downloaded here"
    assert "\n" not in opened["kwargs"]["prompt"]


def test_the_launch_path_asks_again_rather_than_calling_an_unjudged_pr_fine(monkeypatch, tmp_path):
    """Anything merging to the base branch between the click and here puts this PR's
    verdict back to `UNKNOWN`, and `broken_reason` reads one as clean -- so without the
    second ask the pick opens nothing, reports success, and leaves the PR as red as it
    was. The scan's own re-ask cannot cover this: it ran before the click."""
    view = pr(mergeable="UNKNOWN", statusCheckRollup=[])
    code, opened = run_one_with(monkeypatch, tmp_path, view, then={"mergeable": "CONFLICTING"})
    assert code == 0
    assert "merge conflict" in opened["kwargs"]["prompt"]


def test_the_background_mode_does_not_open_a_tab(monkeypatch, tmp_path):
    _code, opened = run_one_with(monkeypatch, tmp_path, pr(mergeable="CONFLICTING"), "claude-bg")
    assert "bg" in opened
    assert "kwargs" not in opened


def test_an_open_worktree_on_the_head_branch_is_used_and_nothing_is_cut(monkeypatch, tmp_path):
    """The second click on the same PR. `cut_tree` raises rather than returning, so this
    fails loudly if the reuse branch is ever dropped."""

    def explode(*_a, **_k):
        raise AssertionError("a worktree already on the branch must not be cut again")

    (tmp_path / "carameli").mkdir(exist_ok=True)
    root = tmp_path / "w"
    root.mkdir(exist_ok=True)
    (tmp_path / "w" / "carameli").mkdir(exist_ok=True)
    opened: dict = {}
    monkeypatch.setattr(menu, "pr_view", lambda _dir, _n: pr(mergeable="CONFLICTING"))
    monkeypatch.setattr(fix_prs, "existing_tree", lambda *a, **k: (Path("/trees/held"), ""))
    monkeypatch.setattr(fix_prs, "cut_tree", explode)
    monkeypatch.setattr(
        fix_prs.agent_tabs,
        "open_agent",
        lambda *args, **kwargs: opened.update(args=args) or 0,
    )
    assert fix_prs.run_one(menu.Pick("carameli", 412), root, agent_models.Launch("claude")) == 0
    assert opened["args"][1] == Path("/trees/held")


def test_a_branch_held_outside_the_tier_stops_the_run_and_opens_nothing(
    monkeypatch, tmp_path, capsys
):
    """A refusal is not "no worktree yet": cutting anyway is what git would reject, and
    opening an agent somewhere else is what nobody asked for."""

    def explode(*_a, **_k):
        raise AssertionError("nothing should be cut or opened")

    (tmp_path / "carameli").mkdir(exist_ok=True)
    root = tmp_path / "w"
    root.mkdir(exist_ok=True)
    (tmp_path / "w" / "carameli").mkdir(exist_ok=True)
    monkeypatch.setattr(menu, "pr_view", lambda _dir, _n: pr(mergeable="CONFLICTING"))
    monkeypatch.setattr(
        fix_prs, "existing_tree", lambda *a, **k: (None, "agent/x is checked out at C:/ws/devkit")
    )
    monkeypatch.setattr(fix_prs, "cut_tree", explode)
    monkeypatch.setattr(fix_prs.agent_tabs, "open_agent", explode)
    code = fix_prs.run_one(menu.Pick("carameli", 412), root, agent_models.Launch("claude"))
    assert code == fix_prs.EXIT_FAILED
    assert "checked out at C:/ws/devkit" in capsys.readouterr().err


def test_a_pr_gh_cannot_read_is_a_failure_rather_than_a_silent_skip(monkeypatch, tmp_path):
    code, opened = run_one_with(monkeypatch, tmp_path, {})
    assert code == fix_prs.EXIT_FAILED
    assert not opened


def test_a_batch_reports_the_worst_outcome(monkeypatch, tmp_path):
    """One failure among three must not be reported as a green run."""
    codes = iter([0, 1, 0])
    monkeypatch.setattr(fix_prs, "run_one", lambda *a, **k: next(codes))
    picks = [menu.Pick("a", 1), menu.Pick("a", 2), menu.Pick("a", 3)]
    assert fix_prs.run(picks, tmp_path, agent_models.Launch("claude")) == 1


# --- the planned path ---------------------------------------------------------------


@pytest.fixture
def root(tmp_path):
    """A projects root with a devkit and a carameli checkout."""
    for name in ("devkit", "carameli"):
        (tmp_path / name).mkdir()
    return tmp_path


def capture_sessions(monkeypatch):
    opened: list[dict] = []
    monkeypatch.setattr(
        fix_prs,
        "open_session",
        lambda launch, tree, branch, prompt, title, runner=None: (
            opened.append(
                {
                    "mode": launch.agent,
                    "tree": tree,
                    "branch": branch,
                    "prompt": prompt,
                    "title": title,
                    "launch": launch,
                }
            )
            or 0
        ),
    )
    return opened


def test_a_planned_pr_gets_its_evidence_placed_and_the_plans_prompt(monkeypatch, root):
    placed = []
    monkeypatch.setattr(fix_prs, "existing_tree", lambda *a: (None, ""))
    monkeypatch.setattr(fix_prs, "refresh_head", lambda *a: "")
    monkeypatch.setattr(
        fix_prs, "cut_tree", lambda *a: root / "carameli" / ".claude" / "worktrees" / "x"
    )
    monkeypatch.setattr(
        evidence, "place", lambda f, tree, sub="": placed.append((f.number, tree, sub))
    )
    opened = capture_sessions(monkeypatch)
    assert fix_prs.dispatch_pr(failure(), root, agent_models.Launch("claude")) == 0
    assert placed == [(412, root / "carameli" / ".claude" / "worktrees" / "x", "")]
    assert opened[0]["branch"] == "agent/sweep-labels-0904"
    assert opened[0]["title"] == "carameli #412"
    assert opened[0]["prompt"] == fix_prs.tab_safe(fix_prs.fix_prompts.pr_prompt(failure()))


def test_a_planned_pr_whose_branch_is_held_elsewhere_opens_nothing(monkeypatch, root, capsys):
    monkeypatch.setattr(fix_prs, "existing_tree", lambda *a: (None, "held at C:/elsewhere"))
    monkeypatch.setattr(fix_prs, "cut_tree", lambda *a: pytest.fail("must not cut"))
    assert (
        fix_prs.dispatch_pr(failure(), root, agent_models.Launch("claude")) == fix_prs.EXIT_FAILED
    )
    assert "held at C:/elsewhere" in capsys.readouterr().err


def test_an_upstream_decision_opens_one_session_in_devkit_with_every_projects_logs(
    monkeypatch, root
):
    """The v0.11.21 shape: three consumers, one devkit worktree, the logs of each under
    their own name, and one prompt naming all three PRs."""
    group = (
        failure(project="carameli", number=412, url="u/412"),
        failure(project="roguelike", number=16, url="u/16"),
    )
    decision = fix_plan.Decision(fix_plan.UPSTREAM, "one vendored failure", group)
    cut = []
    placed = []
    monkeypatch.setattr(fix_prs.tb, "detect_default_branch", lambda _git: "main")
    monkeypatch.setattr(
        fix_prs,
        "cut_fresh_tree",
        lambda project_dir, branch, base, runner: (
            cut.append((project_dir, branch, base))
            or (root / "devkit" / ".claude" / "worktrees" / "fix", branch)
        ),
    )
    monkeypatch.setattr(evidence, "place", lambda f, tree, sub="": placed.append((f.project, sub)))
    opened = capture_sessions(monkeypatch)
    assert fix_prs.dispatch_fresh(decision, root, agent_models.Launch("claude-bg")) == 0
    assert cut[0][0] == root / "devkit"
    assert cut[0][1].startswith("agent/fix-") and cut[0][2] == "main"
    assert placed == [("carameli", "carameli-pr-412"), ("roguelike", "roguelike-pr-16")]
    assert opened[0]["mode"] == "claude-bg"
    assert "u/412" in opened[0]["prompt"] and "u/16" in opened[0]["prompt"]
    assert opened[0]["title"].startswith("devkit agent/fix-")


def test_a_red_default_branch_opens_in_its_own_project_with_the_branch_prompt(monkeypatch, root):
    red = failure(
        kind=fix_plan.BRANCH, head="", number=0, workflow="PR Gate", run_id="55", sha="fb17a310"
    )
    decision = fix_plan.Decision(fix_plan.DISPATCH, "PR Gate failing", (red,))
    cut = []
    monkeypatch.setattr(
        fix_prs,
        "cut_fresh_tree",
        lambda project_dir, branch, base, runner: (
            cut.append((project_dir, branch, base))
            or (root / "carameli" / ".claude" / "worktrees" / "m", branch)
        ),
    )
    monkeypatch.setattr(evidence, "place", lambda *a, **k: None)
    opened = capture_sessions(monkeypatch)
    assert fix_prs.dispatch_fresh(decision, root, agent_models.Launch("claude")) == 0
    assert cut[0][0] == root / "carameli" and cut[0][2] == "main"
    assert "red on origin/main itself" in opened[0]["prompt"]
    assert opened[0]["title"] == "carameli main"


def test_a_red_default_branch_prompt_names_the_commit_its_tree_was_cut_at(monkeypatch, root):
    """4fb406da: the tree was cut past the red run, and the prompt still said the failure
    reproduces there."""
    red = failure(
        kind=fix_plan.BRANCH, head="", number=0, workflow="PR Gate", run_id="55", sha="b421be2daf40"
    )
    decision = fix_plan.Decision(fix_plan.DISPATCH, "PR Gate failing", (red,))
    tree = root / "carameli" / ".claude" / "worktrees" / "m"
    monkeypatch.setattr(fix_prs, "cut_fresh_tree", lambda *_a: (tree, "agent/fix"))
    monkeypatch.setattr(evidence, "place", lambda *a, **k: None)
    monkeypatch.setattr(
        fix_prs.sweep,
        "git_for",
        lambda _path: fake_git({("rev-parse", "HEAD"): (0, "69d1674aaaaabbbb\n")}),
    )
    opened = capture_sessions(monkeypatch)
    assert fix_prs.dispatch_fresh(decision, root, agent_models.Launch("claude")) == 0
    prompt = opened[0]["prompt"]
    assert "cut at 69d1674aaaaa" in prompt
    assert "git log b421be2daf40..HEAD" in prompt
    assert "so the failure reproduces here" not in prompt


def test_a_nightly_decision_opens_in_its_own_project_off_its_default_branch(monkeypatch, root):
    monkeypatch.setenv("DEVKIT_HOST", "desktop-pc1")
    nightly = failure(
        kind=fix_plan.NIGHTLY, head="", base="master", workflow="Nightly", number=9, run_id="55"
    )
    decision = fix_plan.Decision(fix_plan.DISPATCH, "Nightly failing", (nightly,))
    cut = []
    monkeypatch.setattr(
        fix_prs,
        "cut_fresh_tree",
        lambda project_dir, branch, base, runner: (
            cut.append((project_dir, branch, base))
            or (root / "carameli" / ".claude" / "worktrees" / "n", branch)
        ),
    )
    monkeypatch.setattr(evidence, "place", lambda *a, **k: None)
    opened = capture_sessions(monkeypatch)
    assert fix_prs.dispatch_fresh(decision, root, agent_models.Launch("codex")) == 0
    assert cut == [
        (
            root / "carameli",
            # Local, as `task_branch.branch_name` dates it: a UTC date here failed
            # every push gate west of Greenwich for the hours after UTC midnight.
            "agent/fix-nightly-pc1-" + _dt.date.today().strftime("%m%d"),
            "master",
        )
    ]
    assert "Nightly workflow in carameli" in opened[0]["prompt"]
    assert opened[0]["title"] == "carameli Nightly"


def test_a_fresh_cut_git_refused_opens_nothing(monkeypatch, root, capsys):
    decision = fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(kind=fix_plan.NIGHTLY, head=""),))
    monkeypatch.setattr(fix_prs, "cut_fresh_tree", lambda *a: (None, "agent/fix-nightly-0918"))
    monkeypatch.setattr(fix_prs, "open_session", lambda *a, **k: pytest.fail("nothing to open in"))
    assert (
        fix_prs.dispatch_fresh(decision, root, agent_models.Launch("claude")) == fix_prs.EXIT_FAILED
    )
    assert "could not cut agent/fix-nightly-0918" in capsys.readouterr().err


def test_a_checkout_the_workspace_does_not_have_opens_nothing(monkeypatch, root, capsys):
    decision = fix_plan.Decision(
        fix_plan.DISPATCH, "n", (failure(kind=fix_plan.NIGHTLY, head="", project="ghost"),)
    )
    assert (
        fix_prs.dispatch_fresh(decision, root, agent_models.Launch("claude")) == fix_prs.EXIT_FAILED
    )
    assert "no checkout 'ghost'" in capsys.readouterr().err


def planned(monkeypatch, root, failures, latest="v0.11.21"):
    """`run_plan` with the scan, the evidence and the dispatches all replaced."""
    sent: list[str] = []
    monkeypatch.setattr(menu, "scan", lambda _ws: {"carameli": [], "devkit": []})
    monkeypatch.setattr(evidence, "collect", lambda _ws, _found: failures)
    monkeypatch.setattr(evidence, "newest_release", lambda _devkit: latest)
    monkeypatch.setattr(
        fix_prs, "dispatch_pr", lambda f, *_a: sent.append(f"pr {f.project}#{f.number}") or 0
    )
    monkeypatch.setattr(
        fix_prs,
        "dispatch_fresh",
        lambda d, *_a: sent.append(f"{d.action} {','.join(f.project for f in d.failures)}") or 0,
    )
    return sent


def test_the_plan_is_printed_and_a_dry_run_opens_nothing(monkeypatch, root, capsys):
    release = failure(
        head="release/v0.12.0",
        number=2,
        signature=("tests/test_new_project.py::" + fix_plan.RELEASE_TEST,),
    )
    sent = planned(monkeypatch, root, [failure(), release])
    assert fix_prs.run_plan(root, agent_models.Launch("claude"), dry_run=True, redo=False) == 0
    out = capsys.readouterr().out
    assert "dispatch carameli #412" in out
    assert "skip     carameli #2 -- red by construction" in out
    assert sent == []


def test_a_click_sends_what_is_new_records_it_and_a_second_click_sends_nothing(
    monkeypatch, root, capsys
):
    """The ledger is the whole reason a click is safe to repeat: the second one reports
    the first rather than spending a second session on the same failure."""
    sent = planned(monkeypatch, root, [failure()])
    assert fix_prs.run_plan(root, agent_models.Launch("claude"), dry_run=False, redo=False) == 0
    assert sent == ["pr carameli#412"]
    ledger = fix_ledger.read_ledger(fix_prs.worktree.boxes_root(root) / fix_ledger.LEDGER_NAME)
    assert list(ledger) == [
        fix_ledger.decision_key(fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(),)))
    ]

    capsys.readouterr()
    assert fix_prs.run_plan(root, agent_models.Launch("claude"), dry_run=False, redo=False) == 0
    assert sent == ["pr carameli#412"]
    assert "already dispatched" in capsys.readouterr().out

    assert fix_prs.run_plan(root, agent_models.Launch("claude"), dry_run=False, redo=True) == 0
    assert sent == ["pr carameli#412", "pr carameli#412"]


def test_a_repushed_pr_that_is_still_red_is_sent_again(monkeypatch, root):
    """A new head sha is a new key: the fix an agent pushed did not work, and that is
    worth a second look rather than a ledger line saying it was handled."""
    sent = planned(monkeypatch, root, [failure(sha="first")])
    fix_prs.run_plan(root, agent_models.Launch("claude"), dry_run=False, redo=False)
    monkeypatch.setattr(evidence, "collect", lambda _ws, _found: [failure(sha="second")])
    fix_prs.run_plan(root, agent_models.Launch("claude"), dry_run=False, redo=False)
    assert sent == ["pr carameli#412", "pr carameli#412"]


def test_a_conflict_and_a_refused_commit_go_through_the_branch_path(monkeypatch, root):
    """Both hold a branch in a worktree; neither has a PR number worth a title."""
    sent = planned(
        monkeypatch,
        root,
        [
            failure(number=1, signature=(fix_plan.CONFLICT,)),
            failure(
                kind=fix_plan.COMMIT, number=0, head="agent/i-0919", signature=("commit refused",)
            ),
        ],
    )
    assert fix_prs.run_plan(root, agent_models.Launch("claude"), dry_run=False, redo=False) == 0
    assert sorted(sent) == ["pr carameli#0", "pr carameli#1"]


def test_a_held_decision_is_neither_sent_nor_recorded(monkeypatch, root):
    """A PR behind a red base waits for the base's fixer; the plan says so and the
    click sends nothing at it."""
    red = failure(
        kind=fix_plan.BRANCH,
        number=0,
        head="",
        base="main",
        workflow="PR Gate",
        signature=("t::a",),
    )
    sent = planned(monkeypatch, root, [red, failure(number=1, head="agent/a", signature=("t::a",))])
    assert fix_prs.run_plan(root, agent_models.Launch("claude"), dry_run=False, redo=False) == 0
    assert sent == ["dispatch carameli"]
    ledger = fix_ledger.read_ledger(fix_prs.worktree.boxes_root(root) / fix_ledger.LEDGER_NAME)
    assert [fix_ledger.key_kind(k) for k in ledger] == [fix_plan.BRANCH]


def test_a_dispatch_stamps_the_worktree_with_the_key_it_is_recorded_under(monkeypatch, root):
    """What lets a blocked report from that tree find its ledger entry, whatever branch
    the tree is on."""
    tree = root / "carameli" / ".claude" / "worktrees" / "x"
    tree.mkdir(parents=True)
    monkeypatch.setattr(fix_prs, "existing_tree", lambda *a: (tree, ""))
    monkeypatch.setattr(fix_prs, "refresh_head", lambda *a: "")
    monkeypatch.setattr(evidence, "place", lambda *a, **k: None)
    capture_sessions(monkeypatch)
    claude = agent_models.Launch("claude")
    assert fix_prs.dispatch_pr(failure(), root, claude, None, "pr:carameli:412:k") == 0
    assert fix_prs.fix_reports.read_stamp(tree)["key"] == "pr:carameli:412:k"
    fresh = root / "devkit" / ".claude" / "worktrees" / "f"
    fresh.mkdir(parents=True)
    monkeypatch.setattr(fix_prs.tb, "detect_default_branch", lambda _git: "main")
    monkeypatch.setattr(fix_prs, "cut_fresh_tree", lambda *a: (fresh, "agent/fix"))
    decision = fix_plan.Decision(fix_plan.UPSTREAM, "one vendored failure", (failure(),))
    assert fix_prs.dispatch_fresh(decision, root, claude, None, "upstream:1:k", "upstream:p") == 0
    # The problem and the agent too: the pass matches a dead or blocked session back to
    # the problem it answers, and reads a transcript only for a CLI that leaves one.
    assert fix_prs.fix_reports.read_stamp(fresh) == {
        "key": "upstream:1:k",
        "what": "one vendored failure",
        "when": fix_prs.fix_reports.read_stamp(fresh)["when"],
        "problem": "upstream:p",
        "agent": "claude",
    }
    unstamped = root / "carameli" / ".claude" / "worktrees" / "u"
    unstamped.mkdir(parents=True)
    monkeypatch.setattr(fix_prs, "existing_tree", lambda *a: (unstamped, ""))
    assert fix_prs.dispatch_pr(failure(), root, claude) == 0
    assert fix_prs.fix_reports.read_stamp(unstamped) == {}, "a hand pick has no ledger key"


NOT_FAST_FORWARD = "fatal: Not possible to fast-forward, aborting.\n"
DUBIOUS = (
    "fatal: detected dubious ownership in repository at 'C:/w/t'\n"
    "To add an exception for this directory, call:\n"
)


def tree_git(
    porcelain: str = "", ff_ok: bool = True, refused: str = "", ff_error: str = NOT_FAST_FORWARD
):
    """A `git_for` whose tree is `porcelain`-dirty and whose fast-forward may fail;
    `refused` is what git says to every call when it will not read the tree at all."""
    calls: list[tuple[str, ...]] = []

    def git_for(_tree):
        def git(*args):
            calls.append(args)
            if refused:
                return subprocess.CompletedProcess(args, 128, "", refused)
            if args[0] == "status":
                return subprocess.CompletedProcess(args, 0, porcelain, "")
            if args[0] == "merge":
                return subprocess.CompletedProcess(
                    args, 0 if ff_ok else 128, "", "" if ff_ok else ff_error
                )
            return subprocess.CompletedProcess(args, 0, "", "")

        return git

    return git_for, calls


def test_a_clean_reused_tree_is_fast_forwarded_to_origin_and_a_dirty_one_is_left(tmp_path):
    """The prompt tells the fixer the branch already carries its base, which is true
    of origin's head after the pass's update and not of a local branch checked out
    before it; a push from the stale one is refused every pass after."""
    git_for, calls = tree_git()
    assert fix_prs.refresh_head(tmp_path, "agent/x", git_for) == ""
    assert calls == [
        ("fetch", "--quiet", "origin", "agent/x"),
        ("status", "--porcelain"),
        ("merge", "--ff-only", "origin/agent/x"),
    ]
    git_for, calls = tree_git(porcelain=" M a.py\n")
    assert "uncommitted" in fix_prs.refresh_head(tmp_path, "agent/x", git_for)
    assert calls[-1][0] == "status", "a session's edits are never merged over"
    git_for, _calls = tree_git(ff_ok=False)
    assert "diverged" in fix_prs.refresh_head(tmp_path, "agent/x", git_for)


def test_a_tree_git_will_not_read_is_said_as_that_not_as_a_divergence(tmp_path):
    """sports_betting #48's prompt said the branch "has diverged from origin": git had
    refused the Administrators-owned tree, so the fetch failed silently, an unreadable
    status read as clean, and the refused fast-forward read as divergence. The branch was
    five commits behind, and the fixer spent turns proving it."""
    git_for, calls = tree_git(refused=DUBIOUS)
    said = fix_prs.refresh_head(tmp_path, "agent/x", git_for)
    assert "diverged" not in said
    assert said == (
        "left as is: git could not read the tree: "
        "fatal: detected dubious ownership in repository at 'C:/w/t'"
    )
    assert [c[0] for c in calls] == ["fetch", "status"], "nothing merged over an unread tree"
    git_for, _calls = tree_git(ff_ok=False, ff_error="error: cannot lock ref 'HEAD'\n")
    assert fix_prs.refresh_head(tmp_path, "agent/x", git_for) == (
        "left as is: git refused the fast-forward: error: cannot lock ref 'HEAD'"
    )


def test_a_planned_pr_is_refreshed_before_its_fixer_opens_and_a_refused_commit_is_not(
    monkeypatch, root, capsys
):
    """A refused commit's tree is the session's own edits, dirty by definition."""
    refreshed = []
    monkeypatch.setattr(fix_prs, "existing_tree", lambda *a: (root / "carameli" / "t", ""))
    monkeypatch.setattr(
        fix_prs, "refresh_head", lambda tree, branch: refreshed.append(branch) or "stale"
    )
    monkeypatch.setattr(evidence, "place", lambda *a, **k: None)
    capture_sessions(monkeypatch)
    assert fix_prs.dispatch_pr(failure(), root, agent_models.Launch("claude")) == 0
    refused = failure(kind=fix_plan.COMMIT, number=0, head="agent/i", signature=("x refused",))
    assert fix_prs.dispatch_pr(refused, root, agent_models.Launch("claude")) == 0
    assert refreshed == ["agent/sweep-labels-0904"]
    assert "stale" in capsys.readouterr().out


def test_base_lag_is_checked_at_dispatch_against_a_fresh_fetch_of_the_base(tmp_path):
    """carameli #474's fixer was told its head was "already up to date with its base"
    while master already held the brotli bump that was the whole fix: the plan read
    `behind` once at the start of the pass, and nothing looked again when the tree
    opened. "" only when git says the head carries the base's tip."""
    calls: list[tuple[str, ...]] = []
    counted = ("rev-list", "--count", "HEAD..origin/master")

    def git_for(answer):
        table = fake_git({counted: answer, ("fetch", "--quiet", "origin", "master"): (0, "")})
        return lambda _tree: lambda *args: calls.append(args) or table(*args)

    assert fix_trees.base_lag(tmp_path, "master", git_for((0, "0\n"))) == ""
    assert calls == [("fetch", "--quiet", "origin", "master"), counted]
    lag = fix_trees.base_lag(tmp_path, "master", git_for((0, "3\n")))
    assert lag == "origin/master has 3 commits it does not"
    one = fix_trees.base_lag(tmp_path, "master", git_for((0, "1\n")))
    assert one == "origin/master has 1 commit it does not"
    unknown = "git could not say whether it carries origin/master"
    assert fix_trees.base_lag(tmp_path, "master", git_for((128, ""))) == unknown
    assert fix_trees.base_lag(tmp_path, "master", git_for((0, "garbled"))) == unknown


def test_a_red_prs_fixer_is_told_how_far_behind_its_base_the_tree_is(monkeypatch, root):
    asked = []
    monkeypatch.setattr(fix_prs, "existing_tree", lambda *a: (root / "carameli" / "t", ""))
    monkeypatch.setattr(fix_prs, "refresh_head", lambda *a: "")
    monkeypatch.setattr(evidence, "place", lambda *a, **k: None)
    lag = "origin/main has 2 commits it does not"
    monkeypatch.setattr(fix_prs, "base_lag", lambda tree, base: asked.append(base) or lag)
    opened = capture_sessions(monkeypatch)
    assert fix_prs.dispatch_pr(failure(), root, agent_models.Launch("claude")) == 0
    assert asked == ["main"]
    assert lag in opened[0]["prompt"]
    assert "already up to date" not in opened[0]["prompt"]
    refused = failure(kind=fix_plan.COMMIT, number=0, head="agent/i", signature=("x refused",))
    assert fix_prs.dispatch_pr(refused, root, agent_models.Launch("claude")) == 0
    assert asked == ["main"], "a refused commit is the session's own edits, not a PR head"


def test_a_tree_left_as_is_is_named_in_its_fixers_prompt(monkeypatch, root):
    monkeypatch.setattr(fix_prs, "existing_tree", lambda *a: (root / "carameli" / "t", ""))
    monkeypatch.setattr(
        fix_prs, "refresh_head", lambda *a: "left as is: the tree has uncommitted changes"
    )
    monkeypatch.setattr(evidence, "place", lambda *a, **k: None)
    opened = capture_sessions(monkeypatch)
    assert fix_prs.dispatch_pr(failure(), root, agent_models.Launch("claude")) == 0
    left = "the tree has uncommitted changes"
    made = fix_trees.provenance(root / "carameli" / "t")
    notes = fix_prs.fix_prompts.TreeNotes(left=left, made=made)
    expected = fix_prs.fix_prompts.pr_prompt(failure(), notes)
    assert opened[0]["prompt"] == fix_prs.tab_safe(expected)


def test_a_refused_commit_is_titled_by_its_branch(monkeypatch, root):
    monkeypatch.setattr(fix_prs, "existing_tree", lambda *a: (root / "carameli" / "t", ""))
    monkeypatch.setattr(fix_prs, "refresh_head", lambda *a: "")
    monkeypatch.setattr(evidence, "place", lambda *a, **k: None)
    opened = capture_sessions(monkeypatch)
    refused = failure(
        kind=fix_plan.COMMIT, number=0, head="agent/i-0919", signature=("commit refused",)
    )
    assert fix_prs.dispatch_pr(refused, root, agent_models.Launch("claude")) == 0
    assert opened[0]["title"] == "carameli agent/i-0919"
    assert "commit stage refused" in opened[0]["prompt"]


def test_an_upstream_group_and_a_nightly_go_through_the_fresh_branch_path(monkeypatch, root):
    vendored = ("scripts/hooks/tests/test_untested_symbols.py::t",)
    sent = planned(
        monkeypatch,
        root,
        [
            failure(project="carameli", number=1, signature=vendored),
            failure(project="roguelike", number=2, signature=vendored),
            failure(
                kind=fix_plan.NIGHTLY, head="", number=9, sha="", run_id="55", workflow="Nightly"
            ),
        ],
    )
    assert fix_prs.run_plan(root, agent_models.Launch("claude"), dry_run=False, redo=False) == 0
    assert sorted(sent) == ["dispatch carameli", "upstream carameli,roguelike"]


def test_a_nightly_behind_its_tip_is_re_run_by_the_click_too_not_sent_a_session(monkeypatch, root):
    nightly = failure(
        kind=fix_plan.NIGHTLY, head="", number=69, sha="old", tip="new", rerun_file="n.yml"
    )
    sent = planned(monkeypatch, root, [nightly])
    monkeypatch.setattr(
        fix_prs, "rerun_workflow", lambda f, _root: sent.append(f"rerun #{f.number}") or 0
    )
    assert fix_prs.run_plan(root, agent_models.Launch("claude"), dry_run=False, redo=False) == 0
    assert sent == ["rerun #69"]


def test_a_dispatch_that_failed_to_open_is_not_recorded_and_is_the_exit_code(monkeypatch, root):
    planned(monkeypatch, root, [failure()])
    monkeypatch.setattr(fix_prs, "dispatch_pr", lambda *_a: fix_prs.EXIT_FAILED)
    assert (
        fix_prs.run_plan(root, agent_models.Launch("claude"), dry_run=False, redo=False)
        == fix_prs.EXIT_FAILED
    )
    assert fix_ledger.read_ledger(fix_prs.worktree.boxes_root(root) / fix_ledger.LEDGER_NAME) == {}


def test_a_superseded_adoption_is_neither_sent_nor_recorded(monkeypatch, root):
    sent = planned(monkeypatch, root, [failure(head="agent/auto/devkit-upgrade-v0-11-20-0916")])
    assert fix_prs.run_plan(root, agent_models.Launch("claude"), dry_run=False, redo=False) == 0
    assert sent == []


# --- the CLI ----------------------------------------------------------------------


@pytest.fixture
def projects_dir(tmp_path):
    return tmp_path


def test_an_unknown_agent_is_a_usage_error(projects_dir):
    """No picker literal is read as a cancel any more: an agent `choices=` does not
    know is argparse's usage error, exit 2, whatever it looks like."""
    with pytest.raises(SystemExit) as exc:
        fix_prs.main(["--agent", "${input:fixAgent}", "--root", str(projects_dir)])
    assert exc.value.code == 2


def test_no_picks_is_the_planned_path(projects_dir, monkeypatch):
    seen = {}
    monkeypatch.setattr(
        fix_prs, "run_plan", lambda ws, launch, dry_run, redo: seen.update(locals()) or 0
    )
    assert fix_prs.main(["--agent", "codex", "--dry-run", "--root", str(projects_dir)]) == 0
    assert (seen["launch"].agent, seen["dry_run"], seen["redo"]) == ("codex", True, False)
    assert seen["ws"] == projects_dir.resolve()


def test_picks_by_hand_skip_the_plan(projects_dir, monkeypatch):
    ran = {}
    monkeypatch.setattr(fix_prs, "run_plan", lambda *a, **k: pytest.fail("picks must not plan"))
    monkeypatch.setattr(
        fix_prs, "run", lambda picks, ws, launch: ran.update(picks=picks, mode=launch.agent) or 0
    )
    code = fix_prs.main(
        ["--picks", "devkit:88 roguelike:16", "--agent", "claude-bg", "--root", str(projects_dir)]
    )
    assert code == 0
    assert ran == {
        "picks": [menu.Pick("devkit", 88), menu.Pick("roguelike", 16)],
        "mode": "claude-bg",
    }


def test_the_cli_carries_the_model_pick_to_every_session_it_opens(projects_dir, monkeypatch):
    """`--model`/`--effort` are carried, never interpreted, all the way from the picker.

    The pair reaches `main` as the quick-pick's own tokens -- `<agent>:<id>` and a bare
    level -- and `main`'s only job is to turn them into the `Options` every dispatch
    below it takes. It is the flags that must arrive, so this asserts those rather than
    the tokens: they are what the agent is actually opened with, and they are where the
    two CLIs stop agreeing.
    """
    seen = {}
    monkeypatch.setattr(
        fix_prs, "run_plan", lambda ws, launch, dry_run, redo: seen.update(o=launch) or 0
    )
    assert (
        fix_prs.main(
            [
                "--agent",
                "codex",
                "--dry-run",
                "--model=codex:gpt-6-astra",
                "--effort=xhigh",
                "--root",
                str(projects_dir),
            ]
        )
        == 0
    )
    assert seen["o"].flags("codex") == [
        "-m",
        "gpt-6-astra",
        "-c",
        'model_reasoning_effort="xhigh"',
    ]


def test_the_default_rows_reach_the_cli_as_no_flags_at_all(projects_dir, monkeypatch):
    """`default` is the picker's "leave it alone", and it must not become a flag.

    Both pickers always draw a first row, so `--model=default --effort=default` is the
    argument list of an ordinary click that answered neither question. It has to open
    exactly the session that today's `fix-prs.py` opens with no flags: passing the
    configured value instead would pin it at the moment of the click, which is not what
    the row says.
    """
    seen = {}
    monkeypatch.setattr(
        fix_prs, "run_plan", lambda ws, launch, dry_run, redo: seen.update(o=launch) or 0
    )
    fix_prs.main(
        [
            "--dry-run",
            "--model=default",
            "--effort=default",
            "--root",
            str(projects_dir),
        ]
    )
    assert seen["o"].flags("claude") == [] and seen["o"].flags("codex") == []


def test_the_scan_is_handed_the_root_itself(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(menu, "scan", lambda root: seen.append(root) or {})
    assert fix_prs.main(["--list", "--root", str(tmp_path / "r")]) == 0
    assert seen == [(tmp_path / "r").resolve()]


def test_workspace_is_no_longer_a_flag(tmp_path, monkeypatch):
    """The retired workspace file's `--workspace` is a usage error, not a silent alias:
    every scheduled task now passes `--root`."""
    monkeypatch.setattr(menu, "scan", lambda root: pytest.fail("nothing may be scanned"))
    with pytest.raises(SystemExit) as exc:
        fix_prs.main(["--list", "--workspace", str(tmp_path / "alex.code-workspace")])
    assert exc.value.code == 2


def test_list_prints_what_is_red_per_checkout(projects_dir, monkeypatch, capsys):
    monkeypatch.setattr(
        menu, "scan", lambda _ws: {"devkit": [pr(mergeable="CONFLICTING")], "carameli": []}
    )
    assert fix_prs.main(["--list", "--root", str(projects_dir)]) == 0
    out = capsys.readouterr().out
    assert "devkit: 1 broken" in out
    assert "#412 agent/sweep-labels-0904 -- merge conflict" in out
    assert "carameli: nothing broken" in out


def test_an_unknown_checkout_is_a_usage_error_not_a_traceback(projects_dir, capsys):
    code = fix_prs.main(["--picks", "nosuch:1", "--root", str(projects_dir)])
    assert code == fix_prs.EXIT_USAGE
    assert "unknown checkout" in capsys.readouterr().err


def test_a_malformed_pick_is_a_usage_error(projects_dir, capsys):
    assert (
        fix_prs.main(["--picks", "carameli:head", "--root", str(projects_dir)])
        == fix_prs.EXIT_USAGE
    )
    assert "does not name a PR number" in capsys.readouterr().err


def test_the_terminal_listing_is_per_checkout_fullest_first():
    found = {"devkit": [pr(mergeable="CONFLICTING")], "carameli": []}
    text = fix_prs.render_scan(found)
    assert text.splitlines()[0] == "devkit: 1 broken"
    assert "  #412 agent/sweep-labels-0904 -- merge conflict" in text
    assert "carameli: nothing broken" in text


def test_the_parser_defaults_to_a_watchable_tab_and_offers_only_the_known_modes():
    """The default is the tab because a session that pushes to a real branch and can merge
    a real PR is one worth being able to interrupt; `choices` is `AGENT_MODES` so a row in
    the task and a mode here can never drift apart. No picks and no flags is the plan."""
    parser = fix_prs.build_parser()
    args = parser.parse_args([])
    assert (args.agent, args.picks, args.list, args.dry_run, args.redo) == (
        "claude",
        "",
        False,
        False,
        False,
    )
    action = next(a for a in parser._actions if a.dest == "agent")
    assert sorted(action.choices) == sorted(fix_prs.AGENT_MODES)


def test_a_tree_the_pass_cuts_is_marked_fixer_work_and_a_persons_tree_is_not(monkeypatch, root):
    """What makes a fixer's PR merge itself: `dispatch_fresh` cut the tree. A fixer sent
    onto a person's PR works in their tree and leaves no mark there."""
    monkeypatch.setattr(fix_prs, "refresh_head", lambda *a: "")
    monkeypatch.setattr(evidence, "place", lambda *a, **k: None)
    capture_sessions(monkeypatch)
    claude = agent_models.Launch("claude")
    fresh = root / "devkit" / ".claude" / "worktrees" / "f"
    fresh.mkdir(parents=True)
    monkeypatch.setattr(fix_prs.tb, "detect_default_branch", lambda _git: "main")
    monkeypatch.setattr(fix_prs, "cut_fresh_tree", lambda *a: (fresh, "agent/fix"))
    decision = fix_plan.Decision(fix_plan.UPSTREAM, "n", (failure(),))
    assert fix_prs.dispatch_fresh(decision, root, claude, None, "upstream:1:k", "p") == 0
    assert (fresh / fix_prs.fix_reports.ORIGIN_FILE).is_file()
    persons = root / "carameli" / ".claude" / "worktrees" / "p"
    persons.mkdir(parents=True)
    monkeypatch.setattr(fix_prs, "existing_tree", lambda *a: (persons, ""))
    assert fix_prs.dispatch_pr(failure(), root, claude, None, "pr:carameli:412:k", "p") == 0
    assert not (persons / fix_prs.fix_reports.ORIGIN_FILE).exists()


def test_a_nightly_fixers_tree_names_its_issue_for_the_pr_to_close(monkeypatch, root):
    """The tracker issue the prompt sends the fixer at is the one its PR closes; an
    upstream session, whose fix lands in devkit and not in that repo, closes nothing."""
    monkeypatch.setattr(evidence, "place", lambda *a, **k: None)
    capture_sessions(monkeypatch)
    claude = agent_models.Launch("claude")
    fresh = root / "carameli" / ".claude" / "worktrees" / "n"
    fresh.mkdir(parents=True)
    monkeypatch.setattr(fix_prs, "cut_fresh_tree", lambda *a: (fresh, "agent/fix-nightly"))
    nightly = failure(kind=fix_plan.NIGHTLY, head="", workflow="Nightly", number=9)
    decision = fix_plan.Decision(fix_plan.DISPATCH, "n", (nightly,))
    assert fix_prs.dispatch_fresh(decision, root, claude, None, "nightly:carameli:9:k", "p") == 0
    assert fix_prs.fix_reports.closing_line(fresh) == "Closes #9"
    monkeypatch.setattr(fix_prs.tb, "detect_default_branch", lambda _git: "main")
    upstream = fix_plan.Decision(fix_plan.UPSTREAM, "n", (nightly,))
    assert fix_prs.dispatch_fresh(upstream, root, claude, None, "upstream:1:k", "p") == 0
    assert fix_prs.fix_reports.closing_line(fresh) == ""


def test_what_dependabot_cannot_do_opens_its_own_prompt_off_the_default_branch(monkeypatch, root):
    monkeypatch.setattr(evidence, "place", lambda *a, **k: None)
    opened = capture_sessions(monkeypatch)
    fresh = root / "carameli" / ".claude" / "worktrees" / "d"
    fresh.mkdir(parents=True)
    cut = []
    monkeypatch.setattr(
        fix_prs,
        "cut_fresh_tree",
        lambda d, branch, base, runner: cut.append(branch) or (fresh, branch),
    )
    found = failure(
        kind=fix_plan.DEPENDABOT,
        head="",
        number=0,
        workflow="Dependabot Updates",
        title="Dependabot in carameli: 1 package(s) with alerts no PR answers",
        signature=(f"{fix_plan.ALERT_ENTRY}urllib3 >= 2.8.0",),
    )
    decision = fix_plan.Decision(fix_plan.DISPATCH, "d", (found,))
    assert fix_prs.dispatch_fresh(decision, root, agent_models.Launch("claude")) == 0
    assert cut[0].startswith("agent/fix-dependabot-updates-")
    assert "urllib3 >= 2.8.0" in opened[0]["prompt"] and opened[0]["title"] == "carameli dependabot"


def test_a_folded_prs_head_is_named_with_the_tree_holding_it(root):
    """753e8b25: the upstream prompt named carameli #395 by URL only, and the devkit
    session searched carameli's worktrees for the tree holding its head."""
    held = root / "carameli" / ".claude" / "worktrees" / "secrets-baseline-lf"
    listing = (
        f"worktree {root / 'carameli'}\nHEAD abc\nbranch refs/heads/master\n\n"
        f"worktree {held}\nHEAD def\nbranch refs/heads/agent/secrets-baseline-lf-0926\n"
    )
    git_for = lambda path: lambda *args: subprocess.CompletedProcess(args, 0, listing, "")
    pr = failure(project="carameli", number=395, head="agent/secrets-baseline-lf-0926")
    unheld = failure(project="carameli", number=396, head="agent/nobody-0926")
    elsewhere = failure(project="ghost", number=1)
    committed = failure(kind=fix_plan.COMMIT, tree="C:/kept")
    found = fix_prs.fix_prompts.with_trees((pr, unheld, elsewhere, committed), root, git_for)
    assert Path(found[0].tree) == held
    assert found[1:] == (unheld, elsewhere, committed)
    text = fix_prs.fix_prompts.upstream_prompt(found, "agent/fix")
    assert f"(its head is checked out in {found[0].tree})" in text
    assert text.count("its head is checked out") == 1


def test_a_fresh_branch_session_is_told_by_the_shape_of_its_first_failure(tmp_path):
    """A local end-to-end red gets the prompt that says how to run it again here, not
    the nightly one, which would send it to a GitHub run it does not have."""
    local = failure(
        kind=fix_plan.LOCAL, number=0, head="", url="", workflow="Local E2E", sha="b31b60c"
    )
    prompt, title = fix_prs.fresh_prompt(
        fix_plan.Decision(fix_plan.DISPATCH, "n", (local,)), tmp_path, "agent/fix-e2e"
    )
    assert prompt == fix_prs.fix_prompts.local_prompt(local, "agent/fix-e2e")
    assert title == "carameli local e2e"
    medium = failure(
        kind=fix_plan.LOCAL, number=0, head="", url="", workflow=fix_plan.MEDIUM_TIER, sha="b31b"
    )
    prompt, title = fix_prs.fresh_prompt(
        fix_plan.Decision(fix_plan.DISPATCH, "n", (medium,)), tmp_path, "agent/fix-tier"
    )
    assert prompt == fix_prs.fix_prompts.local_prompt(medium, "agent/fix-tier")
    assert title == "carameli medium tier"
    nightly = failure(kind=fix_plan.NIGHTLY, number=3, head="", workflow="Nightly")
    prompt, title = fix_prs.fresh_prompt(
        fix_plan.Decision(fix_plan.DISPATCH, "n", (nightly,)), tmp_path, "b"
    )
    assert (prompt, title) == (fix_prs.fix_prompts.nightly_prompt(nightly, "b"), "carameli Nightly")
