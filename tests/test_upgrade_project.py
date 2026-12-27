"""Tests for scripts/upgrade-project.py (adopting a devkit release in a consumer).

**Where the work happens is the interesting half now.** This used to be a suite about
refusals — dirty tree, task branch, unfinished upgrade — each pinned individually, and
each one a state some human had to clear before the tool would run. The adoption moved
into an ephemeral box cut off `origin/<default>`, so those states became unreachable
rather than tolerated, and the tests that pinned them went with them.

What replaced them asserts the property that makes it true: every write is aimed at the
box, and nothing is aimed at the checkout.
"""

import argparse
import contextlib
import datetime as _dt
import json
import string
import subprocess
import types
from pathlib import Path

import project_registry
import pytest
from support import REPO_ROOT, load_script, refuses_retired_flag, sweep

up = load_script("scripts/upgrade-project.py")


@pytest.fixture(autouse=True)
def artifact_elsewhere(tmp_path, monkeypatch):
    """Keep `logs/upgrade.log` out of the real devkit checkout during a test run.

    Every exit from `main` writes the artifact, so without this the suite would
    overwrite whatever a real upgrade had left there -- with the outcome of a run
    against a fixture workspace, which is the most misleading thing it could say."""
    monkeypatch.setattr(up, "REPO_ROOT", tmp_path / "_artifact_root")


def gh_listing(payload, code=0):
    """A `gh` that answers `pr list --json ...` with `payload` (str, or JSON-able)."""
    calls: list[tuple[str, ...]] = []

    def gh(*args: str):
        calls.append(args)
        out = payload if isinstance(payload, str) else json.dumps(payload)
        return subprocess.CompletedProcess(["gh", *args], code, out, "")

    gh.calls = calls
    return gh


@pytest.fixture(autouse=True)
def no_open_adoption_pr(monkeypatch):
    """No test reaches the real `gh`, in either direction.

    `main` asks `open_adoption_pr` about every project it judges stale, so without this
    the whole suite would shell out to a CLI whose answer depends on the machine, the
    network and whatever is open in a real repo -- and the tests that fake `upgrade_one`
    would start passing or failing for reasons nothing in them mentions. The tests that
    are *about* that question install their own `gh` over this one.

    Stubbed at `gh_for` rather than at `open_adoption_pr`, so the predicate itself still
    runs for real everywhere it is called -- a stub of the function would hide a crash
    in it from every test but the six that name it."""
    monkeypatch.setattr(up.sweep, "gh_for", lambda _p: gh_listing([]))


@pytest.fixture(autouse=True)
def on_a_network(monkeypatch):
    """GitHub resolves unless a test says otherwise: the suite never asks the real DNS."""
    monkeypatch.setattr(up.harness_events, "resolves", lambda **_: True)


REAL_HAS_ORIGIN = up.sweep.has_origin


@pytest.fixture(autouse=True)
def every_checkout_has_an_origin(monkeypatch):
    """The fixture workspaces are `git init`ed with no remote; a checkout with none is
    skipped (`SKIP_UNPUBLISHED`), so it has one unless a test says otherwise."""
    monkeypatch.setattr(up.sweep, "has_origin", lambda _path: True)
    monkeypatch.setattr(up, "has_base", lambda _git: True)


@pytest.fixture(autouse=True)
def no_policy_reinstall(monkeypatch):
    """No test reaches the real `install-git-policy.py`, whose `--yes` writes to this
    machine's `~/.devkit` and global git config. The rider's own decisions are pinned in
    `tests/test_policy_runtime.py`; here it answers "nothing to record" unless a test
    installs its own."""
    monkeypatch.setattr(up.policy_runtime, "refresh", lambda *_a, **_kw: [])


REAL_CLAIM = up.job_claims.claim
REAL_RELEASE = up.job_claims.release


@pytest.fixture(autouse=True)
def every_claim_is_won(monkeypatch):
    """No test pushes a claim: a fixture project is no repository of its own, so git would
    look for one above it and could reach a real origin. The tests about the claim put the
    real calls back, over a bare origin they made."""
    won = up.job_claims.Attempt(up.job_claims.WON)
    monkeypatch.setattr(up.job_claims, "claim", lambda *_a, **_kw: won)
    monkeypatch.setattr(up.job_claims, "release", lambda *_a, **_kw: True)


def done(code: int = 0):
    """A stand-in `upgrade_one` result, for the tests that fake the per-project work."""
    return lambda *_a, **_kw: up.Outcome("stub", code)


def test_an_argparse_failure_still_writes_the_artifact():
    """argparse exits 2 from inside `parse_args`, before `main` can reach `_finish`.

    Under the scheduler that is the worst spelling of a failure this script has:
    `pythonw` has no stderr, so the whole record on the machine is a Last Result of 2
    beside an artifact still saying whatever the previous run left -- the exact
    signature found on 2026-08-17, unexplainable from the log precisely because
    nothing owed the log anything on that path.
    """
    with pytest.raises(SystemExit) as stop:
        up.main(["--no-such-flag"])
    assert stop.value.code == 2
    text = (up.REPO_ROOT / up.ARTIFACT).read_text(encoding="utf-8")
    assert "--no-such-flag" in text

    # The two explicit `parser.error` refusals in `main` take the same exit.
    with pytest.raises(SystemExit):
        up.main(["carameli", "--all"])
    text = (up.REPO_ROOT / up.ARTIFACT).read_text(encoding="utf-8")
    assert "--all" in text


# --- the positional that names the checkouts ----------------------------------


def test_the_selection_is_one_comma_delimited_positional():
    """Splitting it back is this function, and it is the whole of the CLI's contract."""
    assert up.project_selection("carameli,data-lake") == ["carameli", "data-lake"]
    assert up.project_selection("") == []
    assert up.project_selection(None) == []
    # Order is kept and duplicates cannot survive: a checkout upgraded twice would cut a
    # second box on a branch the first one already holds.
    assert up.project_selection(" carameli , data-lake ,carameli") == ["carameli", "data-lake"]


def test_a_picker_literal_is_no_longer_a_cancel_but_a_usage_error(monkeypatch):
    """The VS Code task layer is gone, and with it the reading of `${input:...}` as
    *never mind*: a second positional is argparse's usage error, exit 2, written to the
    artifact like any other, and nothing is spawned on the way out."""

    def refuse(*args, **kwargs):
        raise AssertionError("a refused run must not spawn anything")

    monkeypatch.setattr(up.subprocess, "run", refuse)
    with pytest.raises(SystemExit) as exc:
        up.main(["${input:adoptProjects}", "${input:sweepApply}"])
    assert exc.value.code == 2
    assert "argv never parsed" in (up.REPO_ROOT / up.ARTIFACT).read_text(encoding="utf-8")


# --- naming ------------------------------------------------------------------


def test_the_slug_is_what_the_box_tier_names_the_branch_from():
    """`worktree.plan_new` turns it into `<AUTOMATION_PREFIX><slug>-<mmdd>`, so this
    file no longer builds the branch name itself -- one namer, not two that can
    disagree."""
    assert up.upgrade_slug("v0.9.1") == "devkit upgrade v0.9.1"


def test_two_same_day_releases_do_not_share_a_branch_name():
    """A branch name whose PR merged is permanently retired by the branch policy, and
    `worktree.plan_new` disambiguates only against refs that still exist -- a merged
    `--delete-branch` PR leaves none. So when v0.9.0's adoption merged in the morning
    and v0.9.1 ran in the afternoon, the date-only name collided and every commit was
    refused. The tag in the slug is what keeps two same-day releases apart."""
    day = _dt.date(2026, 8, 17)
    first = up.tb.branch_name(up.tb.slugify(up.upgrade_slug("v0.9.0")), set(), day)
    second = up.tb.branch_name(up.tb.slugify(up.upgrade_slug("v0.9.1")), set(), day)
    assert first != second
    # The tag must survive slugification recognisably, or the PR list becomes a wall
    # of identical branch names again.
    assert "v0-9-1" in second


# --- an adoption already up for review ---------------------------------------


def test_an_open_pr_for_this_release_is_found(tmp_path, monkeypatch):
    """The duplicate this exists to prevent: `DEVKIT_VERSION` on the default branch only
    moves when an adoption *merges*, so a PR that is open-but-red leaves every later run
    judging the project out of date. carameli collected three PRs for v0.10.2 that way."""
    gh = gh_listing(
        [
            {"number": 173, "headRefName": "agent/baseline-drift-0819", "url": "u/173"},
            {
                "number": 170,
                "headRefName": "agent/auto/devkit-upgrade-v0-10-2-0819",
                "url": "u/170",
            },
        ]
    )
    monkeypatch.setattr(up.sweep, "gh_for", lambda _p: gh)
    assert up.open_adoption_pr(tmp_path, "v0.10.2") == "#170 u/170"
    assert gh.calls[0][:4] == ("pr", "list", "--state", "open")


def test_an_adoption_opened_before_the_namespace_move_is_still_found(tmp_path, monkeypatch):
    """The one-run window this whole plural stem exists for. Moving the namespace renames
    what the sweep *cuts*; it cannot rename a PR already open on the old spelling, and on
    the first run after the move every in-flight adoption is on one. Match only the new
    stem and the sweep opens a second PR against every consumer that was mid-adoption --
    the exact failure `open_adoption_pr` was written to stop."""
    gh = gh_listing(
        [{"number": 170, "headRefName": "agent/devkit-upgrade-v0-10-2-0819", "url": "u/170"}]
    )
    monkeypatch.setattr(up.sweep, "gh_for", lambda _p: gh)
    assert up.open_adoption_pr(tmp_path, "v0.10.2") == "#170 u/170"


def test_a_same_day_rerun_of_the_same_release_is_still_a_duplicate(tmp_path, monkeypatch):
    """The second run of a day gets `-2` appended, which is exactly the shape that has
    to keep matching -- #175 was `...-0820-2`."""
    gh = gh_listing(
        [{"number": 174, "headRefName": "agent/auto/devkit-upgrade-v0-10-2-0820-2", "url": "u"}]
    )
    monkeypatch.setattr(up.sweep, "gh_for", lambda _p: gh)
    assert up.open_adoption_pr(tmp_path, "v0.10.2").startswith("#174")


def test_an_open_pr_for_a_different_release_is_not_this_one(tmp_path, monkeypatch):
    """v0.10.1's adoption sitting open must not suppress v0.10.2's -- that would be the
    mirror-image bug, an upgrade that never happens. Neither spelling of it may match,
    since the legacy stem widens what counts as a hit."""
    gh = gh_listing(
        [
            {"number": 161, "headRefName": "agent/auto/devkit-upgrade-v0-10-1-0817", "url": "u"},
            {"number": 160, "headRefName": "agent/devkit-upgrade-v0-10-1-0816", "url": "u"},
        ]
    )
    monkeypatch.setattr(up.sweep, "gh_for", lambda _p: gh)
    assert up.open_adoption_pr(tmp_path, "v0.10.2") == ""


def test_no_open_prs_at_all_is_not_a_duplicate(tmp_path, monkeypatch):
    monkeypatch.setattr(up.sweep, "gh_for", lambda _p: gh_listing([]))
    assert up.open_adoption_pr(tmp_path, "v0.10.2") == ""


def test_a_gh_that_cannot_answer_never_blocks_the_upgrade(tmp_path, monkeypatch):
    """No `gh`, no auth, no remote: fail open. A duplicate PR is a nuisance; a scheduled
    upgrade that silently stops running is not."""
    monkeypatch.setattr(up.sweep, "gh_for", lambda _p: gh_listing("", code=1))
    assert up.open_adoption_pr(tmp_path, "v0.10.2") == ""
    monkeypatch.setattr(up.sweep, "gh_for", lambda _p: gh_listing("not json at all"))
    assert up.open_adoption_pr(tmp_path, "v0.10.2") == ""


def test_the_pending_check_closes_the_superseded_ones_first(tmp_path, monkeypatch, capsys):
    """`main` asks one question -- is this release's adoption in flight? -- and the
    superseded ones are closed on the way to the answer, so a project whose v0.11.20 PR
    sat red does not keep it beside the v0.11.21 one."""
    closed: list[tuple[Path, str]] = []
    monkeypatch.setattr(up, "close_superseded", lambda p, t: closed.append((p, t)) or ["#170"])
    monkeypatch.setattr(up, "open_adoption_pr", lambda _p, _t: "#171 u/171")
    assert up.pending_adoption(tmp_path, "carameli", "v0.11.21") == (
        "devkit v0.11.21 is already up for adoption in #171 u/171"
    )
    assert closed == [(tmp_path, "v0.11.21")]
    assert "closed #170, superseded by devkit v0.11.21" in capsys.readouterr().out


RELAND_PROMPT = (
    'agent = "The fix pass reverted a843458ae2192b94ff3459c5324c26d2209c0b50 '
    "(Adopt devkit v0.11.111 (17 vendored file(s)) (#88)) from main: ... "
    'Do not land it unchanged."\n'
)


def queue_on_main(files: dict[str, str]):
    """A git whose `origin/main` holds `files`, listed by `ls-tree` and served by `show`."""

    def git(*args: str):
        if args[0] == "symbolic-ref":
            return subprocess.CompletedProcess(["git", *args], 0, "refs/remotes/origin/main", "")
        if args[0] == "ls-tree":
            assert args[2] == "origin/main"
            return subprocess.CompletedProcess(["git", *args], 0, "\n".join(files) + "\n", "")
        if args[0] == "show":
            ref, path = args[1].split(":", 1)
            assert ref == "origin/main"
            if path in files:
                return subprocess.CompletedProcess(["git", *args], 0, files[path], "")
            return subprocess.CompletedProcess(["git", *args], 128, "", "no such path")
        return subprocess.CompletedProcess(["git", *args], 1, "", "")

    return git


def test_a_reverted_adoption_awaiting_its_reland_is_found_by_its_subject():
    """3d2e813a: agent-terminal's v0.11.111 adoption went in as #88, was reverted as
    #89 with `reland-a843458.toml` queued, and the next run adopted it again unchanged
    as #90, red on the same failure."""
    task = ".devkit-queue/reland-a843458.toml"
    git = queue_on_main({task: RELAND_PROMPT, ".devkit-queue/restart-x.toml": RELAND_PROMPT})
    assert up.awaiting_reland(git, "v0.11.111") == task
    # The subject is matched whole: a release whose tag only shares a prefix is not it.
    assert up.awaiting_reland(git, "v0.11.11") == ""
    assert up.awaiting_reland(git, "v0.11.112") == ""


def test_no_reland_task_or_no_readable_branch_holds_nothing():
    """A queue with only other tasks, an unreadable listing and a checkout with no
    default branch each leave the adoption to go ahead."""
    other = 'agent = "The fix pass reverted abc (Keep dialogs inside the window (#68))"\n'
    assert (
        up.awaiting_reland(queue_on_main({".devkit-queue/reland-894ba8c.toml": other}), "v1") == ""
    )
    assert up.awaiting_reland(queue_on_main({}), "v0.11.111") == ""

    def unreadable(*args: str):
        code = 0 if args[0] == "symbolic-ref" else 128
        return subprocess.CompletedProcess(["git", *args], code, "refs/remotes/origin/main", "")

    assert up.awaiting_reland(unreadable, "v0.11.111") == ""

    def nowhere(*args: str):
        return subprocess.CompletedProcess(["git", *args], 1, "", "")

    assert up.awaiting_reland(nowhere, "v0.11.111") == ""


def test_no_box_is_cut_for_an_adoption_a_reland_task_holds(tmp_path, monkeypatch):
    """The hold is asked before GitHub is: the task is on the ref, so it needs no PR
    lookup, and no superseded PR is closed for a release that is not being adopted."""
    git = queue_on_main({".devkit-queue/reland-a843458.toml": RELAND_PROMPT})
    monkeypatch.setattr(up.sweep, "git_for", lambda _p: git)
    monkeypatch.setattr(up, "close_superseded", lambda _p, _t: pytest.fail("asked GitHub"))
    monkeypatch.setattr(up, "open_adoption_pr", lambda _p, _t: pytest.fail("asked GitHub"))
    held = up.pending_adoption(tmp_path, "agent-terminal", "v0.11.111", online=lambda: True)
    assert "devkit v0.11.111 was reverted" in held
    assert ".devkit-queue/reland-a843458.toml" in held


def test_no_box_is_cut_on_a_machine_that_cannot_look_github_up(tmp_path, monkeypatch, capsys):
    """2e881f69: offline, `open_adoption_pr` failed open, so a night without DNS cut
    agent-terminal a second v0.11.88 box beside its open #11, and the box's commit was
    refused by a branch policy that could not reach GitHub either."""
    monkeypatch.setattr(up, "close_superseded", lambda _p, _t: pytest.fail("asked GitHub"))
    monkeypatch.setattr(up, "open_adoption_pr", lambda _p, _t: pytest.fail("asked GitHub"))
    held = up.pending_adoption(tmp_path, "carameli", "v0.11.88", online=lambda: False)
    assert (
        held == "GitHub cannot be looked up from this machine, so no box is cut for devkit v0.11.88"
    )
    (tmp_path / "carameli").mkdir()
    (tmp_path / "carameli" / "DEVKIT_VERSION").write_text("1234567\n", encoding="utf-8")
    monkeypatch.setattr(up.harness_events, "resolves", lambda **_: False)
    monkeypatch.setattr(up, "latest_tag", lambda _devkit: "v0.11.88")
    monkeypatch.setattr(up, "commit_for", lambda _devkit, _rev: RELEASE_COMMIT)
    monkeypatch.setattr(up, "source_at_tag", lambda *_a: pytest.fail("a box was cut"))
    ws = checkouts_root(tmp_path, "carameli")
    assert up.main(["--all", "--yes", "--root", str(ws), "--devkit", str(tmp_path)]) == 0
    assert "carameli -- GitHub cannot be looked up" in capsys.readouterr().out


def test_an_older_adoption_box_is_discarded_once_a_newer_release_is_adopted(
    tmp_path, monkeypatch, capsys
):
    """v0.11.27 and v0.11.28 adoptions failed before opening a PR and left a box each in
    three consumers, 20-28 uncommitted files apiece. `close_superseded` only closes PRs,
    and reconcile rightly holds a box whose work exists nowhere else -- so reconcile
    reported all six every 15 minutes, after v0.11.31 had long replaced them."""
    Box = up.worktree.Box
    leases = {
        "carameli--old": Box(
            "carameli--old", "carameli", "agent/auto/devkit-upgrade-v0-11-28-0927", 9
        ),
        "carameli--now": Box(
            "carameli--now", "carameli", "agent/auto/devkit-upgrade-v0-11-31-0927", 10
        ),
        "roguelike--old": Box(
            "roguelike--old", "roguelike", "agent/auto/devkit-upgrade-v0-11-28-0927", 11
        ),
        "carameli--task": Box("carameli--task", "carameli", "agent/voicemail-0927", 12),
        "carameli--held": Box(
            "carameli--held", "carameli", "agent/auto/devkit-upgrade-v0-11-27-0926", 13
        ),
    }
    monkeypatch.setattr(up.worktree, "read_leases", lambda _root: leases)
    planned: list[tuple[str, bool]] = []

    def plan(name, _root, force=False, **_kw):
        planned.append((name, force))
        refusal = "3 commit(s) not on origin" if name == "carameli--held" else ""
        return up.worktree.ReapPlan(box=name, refusal=refusal)

    applied: list[str] = []
    monkeypatch.setattr(up.worktree, "plan_reap", plan)
    monkeypatch.setattr(
        up.worktree, "apply_reap", lambda p, _w: applied.append(p.box) or (True, [])
    )
    monkeypatch.setattr(up, "close_superseded", lambda _p, _t: [])
    monkeypatch.setattr(up, "open_adoption_pr", lambda _p, _t: "")
    up.pending_adoption(tmp_path / "carameli", "carameli", "v0.11.31", tmp_path)
    assert sorted(planned) == [("carameli--held", True), ("carameli--old", True)]
    assert applied == ["carameli--old"], "a refused plan is never applied"
    monkeypatch.setattr(up.worktree, "read_leases", lambda _root: {})
    assert up.discard_superseded_boxes("carameli", "v0.11.31", tmp_path) == []
    assert "discarded carameli--old, superseded by devkit v0.11.31" in capsys.readouterr().out


def test_the_commit_names_the_release():
    """Unlike a swept commit, the version really is the description here."""
    assert up.commit_message("v0.5.3", 38) == "Adopt devkit v0.5.3 (38 vendored file(s))"


def test_the_planned_commit_does_not_claim_a_file_count_it_cannot_know(
    tmp_path, capsys, monkeypatch
):
    """The plan is printed before the pull runs, so the count does not exist yet.
    It printed `0` there, which described every applied run wrongly."""
    monkeypatch.setattr(up.sweep, "git_for", lambda _p: refs({}))
    monkeypatch.setattr(up.tb, "detect_default_branch", lambda *_a, **_kw: "master")
    assert up.upgrade_one("carameli", tmp_path, "v0.5.3").code == 0
    printed = capsys.readouterr().out
    assert "<n> vendored file(s)" in printed
    assert "0 vendored file(s)" not in printed


def test_the_pr_body_lists_all_four_pins_and_the_previous_version():
    body = up.pr_body("v0.5.3", "v0.5.2", ["scripts/hooks/stop.py"])
    assert "v0.5.3" in body and "v0.5.2" in body
    assert "DEVKIT_VERSION" in body
    assert "rev:" in body
    assert "ref:" in body
    assert "- `scripts/hooks/stop.py`" in body


def test_the_pr_body_truncates_a_long_file_list():
    files = [f"scripts/hooks/f{i}.py" for i in range(120)]
    body = up.pr_body("v0.5.3", "v0.5.2", files)
    assert f"and {120 - sweep.PR_BODY_FILE_LIMIT} more" in body


# --- is it already current -----------------------------------------------------

# A made-up commit SHA, not a credential — but detect-secrets cannot tell a 40-char hex
# string from a key, so it is allowlisted inline per `.pre-commit-config.yaml`'s note.
RELEASE_COMMIT = "9d95e4471bd60d6f3a2c81e5f7c0a4b8d1e2f3a4"  # pragma: allowlist secret


def refs(contents: dict[str, str], default: str = "master"):
    """A git that serves `git show origin/<default>:<path>` out of `contents`."""
    calls: list[tuple[str, ...]] = []

    def git(*args: str):
        calls.append(args)
        if args[0] == "show":
            path = args[1].split(":", 1)[1]
            if path in contents:
                return subprocess.CompletedProcess(["git", *args], 0, contents[path], "")
            return subprocess.CompletedProcess(["git", *args], 128, "", "no such path")
        if args[:2] == ("symbolic-ref", "refs/remotes/origin/HEAD"):
            return subprocess.CompletedProcess(["git", *args], 0, f"origin/{default}", "")
        return subprocess.CompletedProcess(["git", *args], 0, "", "")

    git.calls = calls  # type: ignore[attr-defined]
    return git


def test_the_stamp_is_read_off_the_ref_not_the_working_tree(tmp_path, monkeypatch):
    """The question is about the branch a PR would target. A static checkout's copy is
    whatever branch it is parked on, which was repeatedly a different answer in both
    directions -- a checkout left on a merged adoption branch reported the new version
    while main still had the old, and one left on an abandoned branch the reverse."""
    git = refs({"DEVKIT_VERSION": "9d95e44\n"})
    monkeypatch.setattr(up.sweep, "git_for", lambda _p: git)
    monkeypatch.setattr(up.tb, "detect_default_branch", lambda *_a, **_kw: "master")
    # The working tree says something else entirely, and is never consulted.
    (tmp_path / "DEVKIT_VERSION").write_text("deadbee\n", encoding="utf-8")

    assert up.is_current_on_remote(tmp_path, RELEASE_COMMIT)
    assert ("show", "origin/master:DEVKIT_VERSION") in git.calls


def test_the_ref_is_fetched_before_it_is_read(tmp_path, monkeypatch):
    """`origin/<default>` is a local ref like any other, and a checkout nobody has
    touched for a week has a week-old copy of it."""
    git = refs({"DEVKIT_VERSION": "9d95e44\n"})
    monkeypatch.setattr(up.sweep, "git_for", lambda _p: git)
    monkeypatch.setattr(up.tb, "detect_default_branch", lambda *_a, **_kw: "master")
    up.is_current_on_remote(tmp_path, RELEASE_COMMIT)
    assert ("fetch", "--quiet", "origin") in git.calls


def test_the_stamp_is_never_compared_against_the_tag_name(tmp_path, monkeypatch):
    """DEVKIT_VERSION holds the upstream **SHA** by contract, so a predicate comparing
    it to `v0.5.3` was false for every project forever."""
    git = refs({"DEVKIT_VERSION": "9d95e44\n"})
    monkeypatch.setattr(up.sweep, "git_for", lambda _p: git)
    monkeypatch.setattr(up.tb, "detect_default_branch", lambda *_a, **_kw: "master")
    assert not up.is_current_on_remote(tmp_path, "v0.5.3")
    assert up.is_current_on_remote(tmp_path, RELEASE_COMMIT)


def test_a_ref_with_no_stamp_on_it_is_not_current(tmp_path, monkeypatch):
    """A project that never vendored, and a `git show` against a branch that has no
    such path, are the same answer: no."""
    git = refs({})
    monkeypatch.setattr(up.sweep, "git_for", lambda _p: git)
    monkeypatch.setattr(up.tb, "detect_default_branch", lambda *_a, **_kw: "master")
    assert not up.is_current_on_remote(tmp_path, RELEASE_COMMIT)


def test_version_on_reads_a_named_path_at_the_ref():
    git = refs({"DEVKIT_VERSION": " abc1234 \n"})
    assert up.version_on(git, "master") == "abc1234"
    assert up.version_on(git, "master", "nope.json") == ""
    # No base branch is not a question that can be answered, so it is not asked.
    assert up.version_on(git, "") == ""


def test_a_provisional_pull_is_never_current():
    """`--allow-dirty` stamps `<rev>-dirty`; those files are at no release at all."""
    assert not up.names_commit("9d95e44-dirty", RELEASE_COMMIT)


def test_a_stamp_that_is_not_a_sha_proves_nothing():
    """`git_head` writes `unknown` when it cannot read the source's HEAD."""
    assert not up.names_commit("unknown", RELEASE_COMMIT)


def test_a_full_length_stamp_matches_too():
    assert up.names_commit(RELEASE_COMMIT, RELEASE_COMMIT)


def test_an_abbreviation_too_short_to_be_a_sha_is_rejected():
    """Guards the prefix test: a 2-char "commit" would match a sixteenth of them."""
    assert not up.names_commit("9d", RELEASE_COMMIT)


def test_currency_cannot_be_proven_without_the_release_commit(tmp_path, monkeypatch):
    """A rev git could not resolve means "cannot tell", and cannot tell is not
    current -- the run proceeds and finds out by pulling."""
    monkeypatch.setattr(
        up.sweep, "git_for", lambda _p: pytest.fail("asked git without a release commit")
    )
    assert not up.is_current_on_remote(tmp_path, "")


def test_the_release_commit_is_resolved_from_the_devkit_checkout():
    """Against the real repo, because the point of `commit_for` is what git says."""
    head = up.commit_for(REPO_ROOT, "HEAD")
    assert len(head) == 40
    assert all(char in string.hexdigits for char in head)
    assert up.commit_for(REPO_ROOT, "no-such-rev-anywhere") == ""


def test_a_real_checkout_stamped_with_devkits_head_is_current(tmp_path, monkeypatch):
    """End to end, with a real SHA and a real abbreviation of it: this is the shape
    every consumer's DEVKIT_VERSION actually has."""
    head = up.commit_for(REPO_ROOT, "HEAD")
    git = refs({"DEVKIT_VERSION": f"{head[:7]}\n"})
    monkeypatch.setattr(up.sweep, "git_for", lambda _p: git)
    monkeypatch.setattr(up.tb, "detect_default_branch", lambda *_a, **_kw: "master")
    assert up.is_current_on_remote(tmp_path, head)


# --- never backwards ----------------------------------------------------------


def receipt(project, tag: str | None):
    """A `DEVKIT_FILES.json` of the shape every pull writes."""
    payload: dict = {"version": 1, "files": {}}
    if tag is not None:
        payload["devkit_tag"] = tag
    (project / "DEVKIT_FILES.json").write_text(json.dumps(payload), encoding="utf-8")
    return project


def test_a_release_this_checkout_has_no_tag_for_is_refused(tmp_path):
    """The release-window state, and what makes this a bug rather than a nuisance:
    carameli had adopted v0.8.0 off the release branch before the tag existed here.
    Every remaining step would then have run backwards -- an older tree pulled over
    it, a commit titled `Adopt devkit v0.7.0`, and a PR calling that an adoption."""
    receipt(tmp_path, "v0.8.0")
    reason = up.unreleased_adoption(tmp_path, ["v0.7.0", "v0.6.0"])
    assert "v0.8.0" in reason and "v0.7.0" in reason
    assert "backwards" in reason


def test_a_release_this_checkout_does_have_is_upgradable(tmp_path):
    receipt(tmp_path, "v0.6.0")
    assert up.unreleased_adoption(tmp_path, ["v0.7.0", "v0.6.0"]) == ""


def test_a_receipt_with_no_recorded_tag_proves_nothing(tmp_path):
    """An `--allow-untagged` pull, or one from before the receipt carried a tag.
    Cannot tell is not ahead -- the line `sync-devkit.stale_pin` draws, for the same
    reason: a check that cried wolf on every un-upgraded project would be ignored."""
    receipt(tmp_path, None)
    assert up.unreleased_adoption(tmp_path, ["v0.7.0"]) == ""


def test_a_project_with_no_receipt_at_all_proves_nothing(tmp_path):
    assert up.unreleased_adoption(tmp_path, ["v0.7.0"]) == ""


def test_nothing_is_concluded_from_an_empty_tag_list(tmp_path):
    """An empty set proves nothing about a project's receipt. Reading "ahead" into it
    would refuse every project in the workspace over a devkit with no tags."""
    receipt(tmp_path, "v0.8.0")
    assert up.unreleased_adoption(tmp_path, []) == ""


def test_the_receipt_is_read_through_sync_devkits_own_reader(tmp_path):
    """Not reparsed here: `DEVKIT_FILES.json` already has a reader that owns its
    format, and a second opinion about which release a project vendored is worse
    than no opinion at all."""
    receipt(tmp_path, "v0.8.0")
    assert up.vendored_release(tmp_path) == "v0.8.0"
    (tmp_path / "DEVKIT_FILES.json").write_text("{ not json", encoding="utf-8")
    assert up.vendored_release(tmp_path) == ""


def test_the_tag_list_is_newest_first_and_agrees_with_the_latest():
    """Against the real checkout, because the split only earns its place if the
    *set* and the *pick* can never disagree about what the newest release is."""
    tags = up.release_tags(REPO_ROOT)
    assert tags and tags[0] == up.latest_tag(REPO_ROOT)


def test_an_unreadable_tag_list_raises_with_gits_words(tmp_path):
    """Not []: an empty list means "devkit has no releases", and every caller acts on
    that -- the refusal to adopt, the first-release plan. A failure has to stay one."""
    with pytest.raises(RuntimeError, match="fatal:"):
        up.release_tags(tmp_path / "no-such-directory")
    with pytest.raises(RuntimeError, match="fatal:"):
        up.latest_tag(tmp_path / "no-such-directory")


def test_the_run_adopts_the_newest_release_and_carries_the_whole_set():
    tag, tags, refusal = up.devkit_releases(REPO_ROOT)
    assert refusal is None
    assert tags and tag == tags[0]


def test_an_unreadable_devkit_is_exit_2_with_gits_words(tmp_path):
    """Exit 2, not the no-tag 1: nothing is known about devkit's releases."""
    tag, tags, refusal = up.devkit_releases(tmp_path / "no-such-directory")
    assert (tag, tags) == ("", [])
    assert refusal and refusal[0] == 2 and "fatal:" in refusal[1]


def test_the_unattended_run_fetches_devkits_tags_before_reading_them(tmp_path):
    """0ac47914: v0.11.55 was tagged upstream at 02:05 and the 15:02 run still read
    v0.11.53 as the newest, then refused a project on v0.11.55 telling a person to
    "Fetch devkit's tags" -- a step the run can take itself."""
    upstream, devkit = tmp_path / "upstream", tmp_path / "devkit"
    subprocess.run(["git", "init", "-q", str(upstream)], check=True)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C"]
    subprocess.run([*git, str(upstream), "commit", "-q", "--allow-empty", "-m", "a"], check=True)
    subprocess.run([*git, str(upstream), "tag", "v0.1.0"], check=True)
    subprocess.run(["git", "clone", "-q", str(upstream), str(devkit)], check=True)
    subprocess.run([*git, str(upstream), "commit", "-q", "--allow-empty", "-m", "b"], check=True)
    subprocess.run([*git, str(upstream), "tag", "v0.1.1"], check=True)
    assert up.release_tags(devkit) == ["v0.1.0"]
    assert up.fetch_tags(devkit) == ""
    assert up.release_tags(devkit) == ["v0.1.1", "v0.1.0"]


@pytest.mark.parametrize(("argv", "fetched"), [(["--all", "--yes"], True), (["--all"], False)])
def test_only_the_applying_unattended_run_fetches(tmp_path, monkeypatch, argv, fetched):
    seen = []
    monkeypatch.setattr(up, "fetch_tags", lambda devkit: seen.append(devkit) or "")
    monkeypatch.setattr(up, "latest_tag", lambda _devkit: None)
    ws = checkouts_root(tmp_path, "carameli")
    up.main([*argv, "--root", str(ws), "--devkit", str(tmp_path)])
    assert bool(seen) is fetched
    namespace = argparse.Namespace(every=True, dry_run="--yes" not in argv)
    assert up.unattended_apply(namespace) is fetched


def test_a_tag_fetch_that_fails_is_said_and_never_raised(tmp_path):
    """The run then reads the tags it has: a stale set is what it read before this."""
    said = up.fetch_tags(tmp_path / "no-such-directory")
    assert said.startswith("upgrade: could not fetch devkit's tags")


def test_a_devkit_with_no_tags_is_exit_1(monkeypatch):
    monkeypatch.setattr(up, "release_tags", lambda _devkit: [])
    assert up.devkit_releases(REPO_ROOT) == ("", [], (1, f"upgrade: {up.NO_TAG}"))


# --- the upgrade happens in a box, never in the checkout ----------------------


class BoxRun:
    """Drives `upgrade_one` past the box tier, recording what it was asked to build.

    Everything the real thing does to disk -- cutting a worktree, pulling, verifying --
    is stubbed. What is asserted is *where* each step was pointed, because the whole
    change is that they point at the box rather than at the checkout.
    """

    def __init__(self, tmp_path, monkeypatch, *, changed=("DEVKIT_VERSION",), ok=True):
        self.box = tmp_path / "boxes" / "data-lake--devkit-upgrade-0812"
        self.box.mkdir(parents=True)
        self.spawned: list[tuple[str, str]] = []
        self.prefixes: list[str] = []
        self.pulled: list[Path] = []
        self.git = RecordingGit()
        plan = types.SimpleNamespace(
            path=str(self.box),
            box=types.SimpleNamespace(
                name="data-lake--devkit-upgrade-0812",
                branch="claude/devkit-upgrade-0812",
                project="data-lake",
            ),
        )

        def plan_new(project, _root, slug, **kw):
            self.spawned.append((project, slug))
            self.prefixes.append(kw.get("branch_prefix", ""))
            return plan

        def apply_new(_plan, _root, **_kw):
            return ok, ["cut it"]

        def fixpoint(project, _source, **_kw):
            self.pulled.append(project)
            return [subprocess.CompletedProcess(["pull"], 0, "moved 36 file(s)", "")], ""

        monkeypatch.setattr(up.worktree, "plan_new", plan_new)
        monkeypatch.setattr(up.worktree, "apply_new", apply_new)
        monkeypatch.setattr(up, "pull_to_fixpoint", fixpoint)
        monkeypatch.setattr(
            up, "verify_pull", lambda *_a: subprocess.CompletedProcess(["check"], 0, "", "")
        )
        monkeypatch.setattr(up, "changed_paths", lambda _g: list(changed))
        monkeypatch.setattr(up, "unreleased_adoption", lambda *_a: "")
        monkeypatch.setattr(up.sweep, "git_for", lambda _p: self.git)
        monkeypatch.setattr(up.sweep, "gh_for", lambda _p: no_pr)
        monkeypatch.setattr(up.tb, "detect_default_branch", lambda *_a, **_kw: "main")
        self.pr_plans: list = []

        def ensure_pr(_gh, plan):
            self.pr_plans.append(plan)
            return ("https://example.test/pr/1", True, "")

        monkeypatch.setattr(up.sweep, "ensure_pr", ensure_pr)

    def run(self, tmp_path):
        return up.upgrade_one(
            "data-lake", tmp_path / "checkout", "v0.8.0", tmp_path / "src", tmp_path
        )


def no_pr(*_args):
    return subprocess.CompletedProcess(["gh"], 0, "[]", "")


def test_the_adoption_is_pulled_into_the_box_not_the_checkout(tmp_path, monkeypatch):
    """The whole change in one assertion. Every refusal this script used to carry named
    a state a long-lived checkout accumulates -- dirty, parked, behind -- and none of
    them is reachable in a worktree younger than the run."""
    run = BoxRun(tmp_path, monkeypatch)
    assert run.run(tmp_path).code == 0
    assert run.spawned == [("data-lake", up.upgrade_slug("v0.8.0"))]
    # And it asks the box tier for the automation namespace, which is the only place
    # `upgrade_branch_stem`'s promise is actually kept -- the stem is what finds a rerun's
    # earlier PR, so a box cut under the session namespace would be a stem that matches
    # nothing and a duplicate PR per run.
    assert run.prefixes == [up.tb.AUTOMATION_PREFIX]
    assert run.pulled == [run.box]


def test_the_commit_and_push_happen_in_the_box(tmp_path, monkeypatch):
    """`git_for` is called for both the checkout (to read refs) and the box (to commit),
    so pointing the write half at the wrong one would not fail loudly."""
    run = BoxRun(tmp_path, monkeypatch)
    run.run(tmp_path)
    assert ("add", "-A") in run.git.calls
    assert ("push", "-u", "origin", "claude/devkit-upgrade-0812") in run.git.calls


def test_the_temp_root_plugin_is_wired_in_the_box_before_the_commit(tmp_path, monkeypatch):
    """7f011bf8: the pull vendored `devkit_temproot`, and no consumer loaded it -- the
    files that load it are the project's own, and no pull touches them. The adoption box
    is where it gets wired, so the adoption PR's gate is what judges the wiring."""
    run = BoxRun(tmp_path, monkeypatch)
    wired: list[Path] = []

    def wire(box):
        wired.append(box)
        assert ("add", "-A") not in run.git.calls, "wired after staging: the commit lacks it"
        return up.temproot_wiring.WIRED

    monkeypatch.setattr(up.temproot_wiring, "wire", wire)
    assert run.run(tmp_path).code == 0
    assert wired == [run.box]


def test_a_quiet_addopts_is_dropped_in_the_box_before_the_commit(tmp_path, monkeypatch):
    """8bbdd581: three consumers still carried the template's old `-q` in `addopts`, so
    an agent's own `-q` made `-qq` and the run printed no "N passed" line. The template
    is a one-shot copy, so the adoption box is what drops it."""
    run = BoxRun(tmp_path, monkeypatch)
    seen: list[Path] = []

    def unquiet(box):
        seen.append(box)
        assert ("add", "-A") not in run.git.calls, "dropped after staging: the commit lacks it"
        return up.temproot_wiring.UNQUIETED

    monkeypatch.setattr(up.temproot_wiring, "unquiet", unquiet)
    assert run.run(tmp_path).code == 0
    assert seen == [run.box]


def test_an_untouched_template_is_refreshed_in_the_box_before_the_commit(tmp_path, monkeypatch):
    """114da279: a template is a one-shot copy, so three consumers still ran the whole
    suite bare weeks after the template stopped. The refresh runs in the box, from the
    devkit worktree at the tag, before anything is staged."""
    run = BoxRun(tmp_path, monkeypatch)
    seen: list[tuple[Path, Path]] = []

    def refresh(box, source):
        seen.append((box, source))
        assert ("add", "-A") not in run.git.calls, "refreshed after staging"
        return []

    monkeypatch.setattr(up.template_refresh, "refresh", refresh)
    assert run.run(tmp_path).code == 0
    assert seen == [(run.box, tmp_path / "src")]


def test_a_served_dashboard_gets_its_switch_on_in_the_box_before_the_commit(tmp_path, monkeypatch):
    """A project whose dashboard the registry at the adopted release declares gets
    `[dashboard] enabled` and `[scripts] enabled` on in the adoption, so its own suite,
    not devkit's, goes red until it keeps its dashboard tests and lists its scripts, and
    that red reaches the project's own fixer."""
    run = BoxRun(tmp_path, monkeypatch)
    (tmp_path / "src").mkdir(exist_ok=True)
    (tmp_path / "src" / "projects.toml").write_text(
        '[settings."devkit.dashboards".data-lake]\ncommand = ["x", "{port}"]\nport = 9000\n',
        encoding="utf-8",
    )
    seen: list[tuple[Path, str, set[str], str]] = []

    def turn_on(box, project, served, table):
        seen.append((box, project, set(served), table))
        assert ("add", "-A") not in run.git.calls, "switched after staging"
        return up.dashboard_switch.turned_on(table)

    monkeypatch.setattr(up.dashboard_switch, "turn_on", turn_on)
    assert run.run(tmp_path).code == 0
    assert seen == [
        (run.box, "data-lake", {"data-lake"}, "dashboard"),
        (run.box, "data-lake", {"data-lake"}, "scripts"),
    ]


def test_the_upgrade_pr_is_labelled_automerge(tmp_path, monkeypatch):
    """An upgrade PR is a vendored copy of an already-released tag, so a green gate
    is the whole review; the label is what lets `reconcile --merge` and the vendored
    workflow land it without a human. Losing it turns every release back into one
    hand-merged PR per consumer."""
    run = BoxRun(tmp_path, monkeypatch)
    assert run.run(tmp_path).code == 0
    assert [plan.pr_labels for plan in run.pr_plans] == [(up.sweep.AUTOMERGE_LABEL,)]


def test_nothing_checks_out_a_branch_in_the_static_checkout(tmp_path, monkeypatch):
    """The old flow ran `checkout -b` in the consumer, which is how a checkout ended up
    parked on an upgrade branch for months afterwards. Nothing does that now."""
    run = BoxRun(tmp_path, monkeypatch)
    run.run(tmp_path)
    assert not [call for call in run.git.calls if call[0] == "checkout"]
    assert not [call for call in run.git.calls if call[0] == "merge"]


def test_the_box_is_left_for_reconcile_to_reap(tmp_path, monkeypatch):
    """Reaping on the strength of a push would destroy the only checkout the work
    exists in whenever the PR call failed. `reconcile` reaps on a *merged* PR."""
    run = BoxRun(tmp_path, monkeypatch)
    monkeypatch.setattr(
        up.worktree, "reap_plan", lambda *_a, **_kw: pytest.fail("reaped its own box")
    )
    assert run.run(tmp_path).code == 0


def test_a_box_that_could_not_be_cut_is_a_failure_not_a_refusal(tmp_path, monkeypatch):
    """Exit 2: nothing about the project is wrong, the machine could not make room."""
    run = BoxRun(tmp_path, monkeypatch, ok=False)
    assert run.run(tmp_path).code == 2


def test_an_already_current_project_commits_nothing(tmp_path, monkeypatch):
    """`main` proves currency off the ref before ever calling here, so reaching this
    means the stamp and the files disagreed. The box holds nothing; leave it."""
    run = BoxRun(tmp_path, monkeypatch, changed=())
    assert run.run(tmp_path).code == 0
    assert not [call for call in run.git.calls if call[0] == "commit"]


def test_the_backwards_check_reads_the_box_not_the_checkout(tmp_path, monkeypatch):
    """The one refusal that survives. It has to ask about the tree a PR would be based
    on, which is the box -- the checkout may be parked anywhere."""
    run = BoxRun(tmp_path, monkeypatch)
    seen: list[Path] = []

    def backwards(project, _tags):
        seen.append(project)
        return "vendored devkit v0.9.0, which this checkout has no tag for"

    monkeypatch.setattr(up, "unreleased_adoption", backwards)
    outcome = run.run(tmp_path)
    assert outcome.code == 1
    assert seen == [run.box]
    assert "v0.9.0" in outcome.detail


def test_a_dry_run_cuts_no_box(tmp_path, monkeypatch, capsys):
    run = BoxRun(tmp_path, monkeypatch)
    assert up.upgrade_one("data-lake", tmp_path / "checkout", "v0.8.0").code == 0
    assert run.spawned == []
    assert "worktree.py new" in capsys.readouterr().out


def test_the_plan_names_every_step_in_order_including_the_plugin_wiring():
    lines = up.plan_lines("data-lake", "", "v0.8.0", "main")
    assert lines[0] == "upgrade: data-lake (unstamped) -> v0.8.0"
    assert [line.split(".")[0].strip() for line in lines[1:]] == [str(n) for n in range(1, 8)]
    assert "temp-root plugin" in lines[3] and "--pull" in lines[2] and "git add" in lines[4]


# --- what gets committed -----------------------------------------------------


class FakeGit:
    def __init__(self, porcelain: str = ""):
        self.porcelain = porcelain

    def __call__(self, *args: str):
        return subprocess.CompletedProcess(
            args=["git", *args], returncode=0, stdout=self.porcelain, stderr=""
        )


def test_changed_paths_reports_everything_the_pull_touched():
    """Safe to take wholesale because the tree was clean beforehand -- the refusal
    above is what makes `add -A` correct rather than reckless."""
    git = FakeGit(" M DEVKIT_VERSION\n M .pre-commit-config.yaml\n?? scripts/hooks/new.py\n")
    assert up.changed_paths(git) == [
        "DEVKIT_VERSION",
        ".pre-commit-config.yaml",
        "scripts/hooks/new.py",
    ]


def test_an_already_current_project_has_nothing_to_commit():
    assert up.changed_paths(FakeGit("")) == []


class RecordingGit:
    """Records calls; `fail_on` makes the first matching call fail."""

    def __init__(self, fail_on: str = ""):
        self.fail_on = fail_on
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, *args: str, env=None):
        self.calls.append(args)
        failed = bool(self.fail_on) and self.fail_on in " ".join(args)
        return subprocess.CompletedProcess(
            args=["git", *args], returncode=1 if failed else 0, stdout="", stderr="nope"
        )


# `_abandon` is gone with the branch it used to unwind. It existed because the old flow
# cut `claude/devkit-upgrade-<mmdd>` in the consumer *before* knowing whether there was
# anything to adopt, so a no-op run had to walk itself back out -- and its four tests
# were all about doing that carefully enough not to lose work. A box is cut in a
# directory of its own and adopted by `reconcile`, so a no-op run leaves the checkout
# exactly as it found it with nothing to undo.


# --- scope: which checkouts `--all` covers -----------------------------------


def test_the_devkit_source_is_never_its_own_upgrade_target():
    """It is where the release comes from; pulling it into itself is meaningless."""
    assert up.select_all([up.Candidate("devkit", is_source=True)]) == [("devkit", up.SKIP_SOURCE)]


def test_the_source_is_reported_as_the_source_even_though_it_never_vendored():
    """devkit has no DEVKIT_VERSION either, and "it never adopted" would be a
    misleading way to describe the repo that publishes the releases."""
    decided = up.select_all([up.Candidate("devkit", adopts=False, is_source=True)])
    assert decided == [("devkit", up.SKIP_SOURCE)]


def test_a_checkout_that_never_vendored_is_skipped_not_refused():
    """A workspace holds checkouts that were never generated from devkit. Passing
    over one is not a failure, and must not colour the exit code of a run that
    upgraded everything it could."""
    assert up.select_all([up.Candidate("reference-repo", adopts=False)]) == [
        ("reference-repo", up.SKIP_UNADOPTED)
    ]


def test_a_project_on_hold_is_skipped_by_the_sweep_not_refused():
    """The nightly `--all` cut boxes for two paused projects and left each holding a
    vendored bump nobody was going to ship. A skip, like the unadopted case: passing
    over it must not colour the exit code of a run that upgraded everything else."""
    assert up.select_all([up.Candidate("ibkr_trader", on_hold=True)]) == [
        ("ibkr_trader", up.SKIP_ON_HOLD)
    ]
    assert "name it explicitly" in up.SKIP_ON_HOLD


def test_candidates_for_marks_the_hold_list_and_only_the_hold_list(tmp_path, monkeypatch):
    for name in ("carameli", "ibkr_trader"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "DEVKIT_VERSION").write_text("abc", encoding="utf-8")
    monkeypatch.setattr(up.sweep, "common_dir", lambda git, path: str(path / ".git"))

    swept = up.candidates_for(
        tmp_path, ["carameli", "ibkr_trader"], tmp_path / "devkit", on_hold={"ibkr_trader"}
    )
    assert [candidate.on_hold for candidate in swept] == [False, True]
    assert up.select_all(swept) == [("carameli", ""), ("ibkr_trader", up.SKIP_ON_HOLD)]

    # Named explicitly, `main` passes no hold list: the skip is for the unattended pass.
    named = up.candidates_for(tmp_path, ["ibkr_trader"], tmp_path / "devkit")
    assert up.select_all(named) == [("ibkr_trader", "")]


def test_a_checkout_with_no_origin_is_skipped_not_boxed(tmp_path, monkeypatch):
    """27544189: d2r_relay, generated `--no-remote`, had a box planned off an
    `origin/HEAD` that cannot exist, and the failure reddened the whole nightly run."""
    for name in ("carameli", "d2r_relay"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "DEVKIT_VERSION").write_text("abc", encoding="utf-8")
    monkeypatch.setattr(up.sweep, "common_dir", lambda git, path: str(path / ".git"))
    monkeypatch.setattr(up.sweep, "has_origin", lambda path: path.name != "d2r_relay")

    built = up.candidates_for(tmp_path, ["carameli", "d2r_relay"], tmp_path / "devkit")
    assert built[1] == up.Candidate("d2r_relay", published=False)
    assert up.select_all(built) == [("carameli", ""), ("d2r_relay", up.SKIP_UNPUBLISHED)]


def test_a_real_checkout_with_no_remote_is_unpublished(tmp_path, monkeypatch):
    monkeypatch.setattr(up.sweep, "has_origin", REAL_HAS_ORIGIN)
    project = tmp_path / "d2r_relay"
    project.mkdir()
    (project / "DEVKIT_VERSION").write_text("abc", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    built = up.candidates_for(tmp_path, ["d2r_relay"], tmp_path / "devkit")
    assert up.select_all(built) == [("d2r_relay", up.SKIP_UNPUBLISHED)]


REAL_HAS_BASE = up.has_base


def test_an_origin_with_no_default_branch_is_skipped_not_fatal(tmp_path, monkeypatch):
    """9794590a: d2r_relay had an origin naming no default branch, its box could not be
    planned, and the v0.11.129 adoption pass exited 2 for every project over it."""
    monkeypatch.setattr(up, "has_base", REAL_HAS_BASE)
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    project = tmp_path / "d2r_relay"
    project.mkdir()
    (project / "DEVKIT_VERSION").write_text("abc", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    subprocess.run(["git", "-C", str(project), "remote", "add", "origin", str(remote)], check=True)
    built = up.candidates_for(tmp_path, ["d2r_relay"], tmp_path / "devkit")
    assert built == [up.Candidate("d2r_relay", based=False)]
    assert up.select_all(built) == [("d2r_relay", up.SKIP_UNBASED)]


def test_an_origin_with_a_default_branch_is_upgraded(tmp_path, monkeypatch):
    monkeypatch.setattr(up, "has_base", REAL_HAS_BASE)
    monkeypatch.setattr(up.sweep, "common_dir", lambda git, path: str(path / ".git"))
    project = tmp_path / "carameli"
    project.mkdir()
    (project / "DEVKIT_VERSION").write_text("abc", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    git = ["git", "-C", str(project), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    subprocess.run([*git, "update-ref", "refs/remotes/origin/main", "HEAD"], check=True)
    built = up.candidates_for(tmp_path, ["carameli"], tmp_path / "devkit")
    assert up.select_all(built) == [("carameli", "")]


def test_unpublished_is_said_before_unbased():
    decided = up.select_all([up.Candidate("x", published=False, based=False)])
    assert decided == [("x", up.SKIP_UNPUBLISHED)]


def test_candidate_at_asks_no_git_of_a_paused_project(tmp_path, monkeypatch):
    (tmp_path / "x").mkdir()
    (tmp_path / "x" / "DEVKIT_VERSION").write_text("abc", encoding="utf-8")
    monkeypatch.setattr(up.sweep, "has_origin", lambda _path: pytest.fail("asked git"))
    assert up.candidate_at(tmp_path / "x", "x", tmp_path / "devkit", True) == up.Candidate(
        "x", on_hold=True
    )


def test_on_hold_is_said_before_unpublished():
    decided = up.select_all([up.Candidate("x", on_hold=True, published=False)])
    assert decided == [("x", up.SKIP_ON_HOLD)]


def test_worktree_siblings_are_upgraded_once_and_the_first_listed_wins():
    """Both would cut `claude/devkit-upgrade-<mmdd>` in one ref store, so the second
    would fail on a branch that already exists -- and land a duplicate PR if it did not."""
    decided = up.select_all(
        [
            up.Candidate("carameli", common_dir="/repos/carameli/.git"),
            up.Candidate("carameli-b", common_dir="/repos/carameli/.git"),
        ]
    )
    assert decided[0] == ("carameli", "")
    assert "shares a repo with carameli" in decided[1][1]


def test_the_sibling_skip_names_the_way_around_it():
    """First-listed-wins is arbitrary when that one turns out to be dirty, so the
    message has to point at the escape hatch: name the sibling explicitly."""
    decided = up.select_all(
        [
            up.Candidate("carameli", common_dir="/repos/carameli/.git"),
            up.Candidate("carameli-b", common_dir="/repos/carameli/.git"),
        ]
    )
    assert "name this one explicitly" in decided[1][1]


def test_two_clones_of_one_remote_are_both_upgraded():
    """Separate ref stores, separate vendored copies -- each needs its own PR."""
    decided = up.select_all(
        [
            up.Candidate("carameli", common_dir="/repos/a/.git"),
            up.Candidate("carameli-clone", common_dir="/repos/b/.git"),
        ]
    )
    assert decided == [("carameli", ""), ("carameli-clone", "")]


def test_checkouts_git_would_not_identify_are_not_collapsed_together():
    """An empty ref store is "unknown", not "the same one" -- bucketing them would
    silently skip every project after the first."""
    decided = up.select_all([up.Candidate("one"), up.Candidate("two")])
    assert decided == [("one", ""), ("two", "")]


def test_candidates_read_the_source_and_the_stamp_off_disk(tmp_path):
    devkit = tmp_path / "devkit"
    devkit.mkdir()
    adopter = tmp_path / "carameli"
    adopter.mkdir()
    (adopter / "DEVKIT_VERSION").write_text("v0.5.2\n", encoding="utf-8")
    (tmp_path / "reference-checkout").mkdir()

    built = up.candidates_for(tmp_path, ["devkit", "carameli", "reference-checkout"], devkit)
    assert [c.is_source for c in built] == [True, False, False]
    assert [c.adopts for c in built] == [True, True, False]


def test_a_missing_checkout_directory_is_an_unadopted_one(tmp_path):
    """`--all` reads names from the registry, which can outlive a directory.
    Reporting the skip beats crashing the whole run on one stale entry."""
    built = up.candidates_for(tmp_path, ["gone"], tmp_path / "devkit")
    assert built == [up.Candidate("gone", adopts=False)]


# --- the CLI scope contract ---------------------------------------------------


# The project registry `main` validates against, as the last `checkouts_root` set it;
# `devkit.onHold` is in the machine file under that root.
REGISTERED: list[str] = []


@pytest.fixture(autouse=True)
def _registry(monkeypatch):
    REGISTERED.clear()
    monkeypatch.setattr(project_registry, "all_projects", lambda *_a, **_k: list(REGISTERED))


def checkouts_root(tmp_path, *names):
    """`tmp_path` as the projects root, with a registry listing `names`."""
    REGISTERED[:] = names
    return tmp_path


def stamps_on_main(monkeypatch, default: str = "main"):
    """Serve `git show origin/<default>:<path>` out of each project directory.

    These tests still say "this project is on that release" by writing DEVKIT_VERSION,
    which is the readable way to express it. The predicate reads it through a ref now,
    so this is the bridge -- and it keeps the suite off the real `git`, which a bare
    `tmp_path` is not a repository for anyway.
    """

    def git_for(path):
        def git(*args: str):
            if args[0] == "show":
                target = Path(path) / args[1].split(":", 1)[1]
                if target.is_file():
                    return subprocess.CompletedProcess(
                        ["git", *args], 0, target.read_text(encoding="utf-8"), ""
                    )
                return subprocess.CompletedProcess(["git", *args], 128, "", "no such path")
            return subprocess.CompletedProcess(["git", *args], 0, "", "")

        return git

    monkeypatch.setattr(up.sweep, "git_for", git_for)
    monkeypatch.setattr(up.tb, "detect_default_branch", lambda *_a, **_kw: default)


def test_a_scope_is_mandatory():
    """Neither branch of the VS Code picker can emit nothing, and a bare run that
    guessed "all" would open PRs nobody asked for."""
    with pytest.raises(SystemExit) as exit_info:
        up.main([])
    assert exit_info.value.code == 2


def test_naming_a_project_and_all_at_once_is_rejected():
    with pytest.raises(SystemExit) as exit_info:
        up.main(["carameli", "--all"])
    assert exit_info.value.code == 2


def test_multi_project_scope_is_comma_delimited():
    assert up.project_selection("carameli, ibkr_trader,carameli") == [
        "carameli",
        "ibkr_trader",
    ]


def test_an_untagged_devkit_stops_the_whole_run_once(tmp_path, capsys):
    """Same fact about devkit for every project; repeating it per project would read
    as four problems rather than one."""
    ws = checkouts_root(tmp_path, "carameli", "carameli-b")
    devkit = tmp_path / "devkit-untagged"
    subprocess.run(["git", "init", "-q", str(devkit)], check=True)
    assert up.main(["--all", "--root", str(ws), "--devkit", str(devkit)]) == 1
    assert capsys.readouterr().err.count("no release tags") == 1


def test_a_devkit_git_cannot_read_is_not_an_untagged_one(tmp_path, capsys):
    """The 2026-09-25 regression. The scheduled run met a checkout git refused for
    dubious ownership and told the operator to cut a first release of a repo at v0.9.1,
    dropping git's own message -- the only line that named the fix. A directory git
    cannot open stands in for the refusal: same exit, same "fatal:" on stderr."""
    ws = checkouts_root(tmp_path, "carameli")
    code = up.main(["--all", "--root", str(ws), "--devkit", str(tmp_path / "nope")])
    err = capsys.readouterr().err
    assert code == 2
    assert "could not read devkit's release tags" in err
    assert "fatal:" in err
    assert "no release tags" not in err


def test_naming_the_devkit_source_is_an_error_not_a_skip(tmp_path, capsys, monkeypatch):
    """A skip is what `--all` does with a checkout it was not asked about. Asked
    directly, this cannot do what the operator wants, and must not exit 0."""
    monkeypatch.setattr(up, "latest_tag", lambda _devkit: "v0.5.3")
    (tmp_path / "devkit").mkdir()
    ws = checkouts_root(tmp_path, "devkit")
    code = up.main(["devkit", "--root", str(ws), "--devkit", str(tmp_path / "devkit")])
    assert code == 2
    assert up.SKIP_SOURCE in capsys.readouterr().err


def test_a_run_where_every_project_is_current_touches_nothing(tmp_path, capsys, monkeypatch):
    """The scheduled-run property, now at workspace scale: proving nothing is stale
    must not cut a branch, and must not build the source worktree either.

    The stamps here are what `sync-devkit.py --pull` really writes -- an abbreviated
    SHA. Written as `v0.5.3` this passed while the shipped predicate could not
    recognise a single real project, and the whole workspace was pulled every run."""
    monkeypatch.setattr(up, "latest_tag", lambda _devkit: "v0.5.3")
    monkeypatch.setattr(up, "commit_for", lambda _devkit, _rev: RELEASE_COMMIT)
    monkeypatch.setattr(
        up, "source_at_tag", lambda *_a: pytest.fail("built a worktree with nothing to pull")
    )
    monkeypatch.setattr(
        up.worktree, "plan_new", lambda *_a, **_kw: pytest.fail("cut a box with nothing to pull")
    )
    stamps_on_main(monkeypatch)
    for name in ("carameli", "ibkr_trader"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "DEVKIT_VERSION").write_text("9d95e44\n", encoding="utf-8")
    ws = checkouts_root(tmp_path, "carameli", "ibkr_trader")
    assert up.main(["--all", "--yes", "--root", str(ws), "--devkit", str(tmp_path)]) == 0
    assert capsys.readouterr().out.count("already on devkit v0.5.3") == 2


def test_the_unattended_pass_refreshes_the_policy_runtime_from_the_run_s_tag(tmp_path, monkeypatch):
    """The rider is asked once per run, with the tag every consumer adopts, the mode,
    and whether this is the `--all` pass -- so the runtime and the consumers can only
    ever move to the same release, and a named-project run never touches the machine."""
    monkeypatch.setattr(up, "latest_tag", lambda _devkit: "v0.5.3")
    monkeypatch.setattr(up, "commit_for", lambda _devkit, _rev: RELEASE_COMMIT)
    stamps_on_main(monkeypatch)
    (tmp_path / "carameli").mkdir()
    (tmp_path / "carameli" / "DEVKIT_VERSION").write_text("9d95e44\n", encoding="utf-8")
    ws = checkouts_root(tmp_path, "carameli")
    asked: list[tuple] = []

    def refresh(devkit, tag, dry_run, every, outcome):
        asked.append((devkit, tag, dry_run, every, outcome))
        return []

    monkeypatch.setattr(up.policy_runtime, "refresh", refresh)
    assert up.main(["--all", "--yes", "--root", str(ws), "--devkit", str(tmp_path)]) == 0
    assert asked == [(tmp_path, "v0.5.3", False, True, up.Outcome)]


def test_a_failed_policy_reinstall_reaches_the_artifact_and_the_exit_code(tmp_path, monkeypatch):
    """Under `pythonw` the artifact and the exit code are the only record. The projects
    are still processed: a stale hook runtime is no reason to leave consumers behind."""
    monkeypatch.setattr(up, "latest_tag", lambda _devkit: "v0.5.3")
    monkeypatch.setattr(up, "commit_for", lambda _devkit, _rev: RELEASE_COMMIT)
    stamps_on_main(monkeypatch)
    (tmp_path / "carameli").mkdir()
    (tmp_path / "carameli" / "DEVKIT_VERSION").write_text("9d95e44\n", encoding="utf-8")
    ws = checkouts_root(tmp_path, "carameli")
    monkeypatch.setattr(
        up.policy_runtime,
        "refresh",
        lambda *_a, **_kw: [up.Outcome(up.policy_runtime.POLICY_SCOPED, 2, "upgrade: refused")],
    )
    assert up.main(["--all", "--yes", "--root", str(ws), "--devkit", str(tmp_path)]) == 2
    artifact = (up.REPO_ROOT / up.ARTIFACT).read_text(encoding="utf-8")
    assert "(policy)" in artifact
    assert "upgrade: refused" in artifact
    # A run-level outcome is not a checkout; the retry line must not offer it.
    assert "upgrade-project.py (policy)" not in artifact


def test_the_unattended_sweep_passes_over_a_project_on_hold(tmp_path, capsys, monkeypatch):
    """`--all` reads `devkit.onHold` off this PC's machine file and upgrades everything
    else; naming the paused project on the command line still upgrades it."""
    monkeypatch.setattr(up, "latest_tag", lambda _devkit: "v0.5.3")
    monkeypatch.setattr(up, "commit_for", lambda _devkit, _rev: RELEASE_COMMIT)
    monkeypatch.setattr(up, "source_at_tag", _no_worktree)
    upgraded: list[str] = []

    def record(*args, **kwargs):
        upgraded.append(args[0] if args else kwargs.get("name", "?"))
        return done()(*args, **kwargs)

    monkeypatch.setattr(up, "upgrade_one", record)
    for name in ("carameli", "ibkr_trader"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "DEVKIT_VERSION").write_text("1234567\n", encoding="utf-8")
    ws = checkouts_root(tmp_path, "carameli", "ibkr_trader")
    (tmp_path / ".devkit-machine.json").write_text(
        json.dumps({sweep.ON_HOLD_SETTING: ["ibkr_trader"]}), encoding="utf-8"
    )

    assert up.main(["--all", "--yes", "--root", str(ws), "--devkit", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert up.SKIP_ON_HOLD in out
    assert "ibkr_trader" not in upgraded and "carameli" in upgraded

    assert up.main(["ibkr_trader", "--yes", "--root", str(ws), "--devkit", str(tmp_path)]) == 0
    assert "ibkr_trader" in upgraded


def test_a_project_on_an_older_release_is_still_upgraded(tmp_path, capsys, monkeypatch):
    """The other half of the predicate: a stamp naming some *other* commit is not
    current, so the run must still do the work rather than report all clear."""
    monkeypatch.setattr(up, "latest_tag", lambda _devkit: "v0.5.3")
    monkeypatch.setattr(up, "commit_for", lambda _devkit, _rev: RELEASE_COMMIT)
    monkeypatch.setattr(up, "source_at_tag", _no_worktree)
    monkeypatch.setattr(up, "upgrade_one", done())
    (tmp_path / "carameli").mkdir()
    (tmp_path / "carameli" / "DEVKIT_VERSION").write_text("1234567\n", encoding="utf-8")
    ws = checkouts_root(tmp_path, "carameli")
    assert up.main(["--all", "--yes", "--root", str(ws), "--devkit", str(tmp_path)]) == 0
    assert "already on devkit" not in capsys.readouterr().out


def test_a_stale_project_whose_adoption_is_already_open_is_left_alone(
    tmp_path, capsys, monkeypatch
):
    """The regression: carameli was stale by the only test this had -- `DEVKIT_VERSION`
    on `master` -- for the whole time #170 sat open with a red gate, so the 03:00 run
    and two reruns each cut a box and opened another identical PR (#174, #175). Being
    stale is not enough; the adoption has to be *missing*."""
    monkeypatch.setattr(up, "latest_tag", lambda _devkit: "v0.5.3")
    monkeypatch.setattr(up, "commit_for", lambda _devkit, _rev: RELEASE_COMMIT)
    monkeypatch.setattr(
        up, "source_at_tag", lambda *_a: pytest.fail("built a worktree for a PR that exists")
    )
    monkeypatch.setattr(
        up.worktree, "plan_new", lambda *_a, **_kw: pytest.fail("cut a second box for one release")
    )
    monkeypatch.setattr(
        up.sweep,
        "gh_for",
        lambda _p: gh_listing(
            [
                {
                    "number": 170,
                    "headRefName": "agent/auto/devkit-upgrade-v0-5-3-0819",
                    "url": "u/170",
                }
            ]
        ),
    )
    (tmp_path / "carameli").mkdir()
    (tmp_path / "carameli" / "DEVKIT_VERSION").write_text("1234567\n", encoding="utf-8")
    ws = checkouts_root(tmp_path, "carameli")
    assert up.main(["--all", "--yes", "--root", str(ws), "--devkit", str(tmp_path)]) == 0
    assert "already up for adoption in #170" in capsys.readouterr().out


def test_one_project_refusing_does_not_stop_the_others(tmp_path, capsys, monkeypatch):
    """Independent repos, independent PRs. Stopping at the first refusal would make
    `--all` useless the moment one checkout is mid-task."""
    monkeypatch.setattr(up, "latest_tag", lambda _devkit: "v0.5.3")
    stamps_on_main(monkeypatch)
    seen: list[str] = []

    def fake_upgrade(name, *_a, **_kw):
        seen.append(name)
        return up.Outcome(name, 1 if name == "carameli" else 0)

    monkeypatch.setattr(up, "upgrade_one", fake_upgrade)
    monkeypatch.setattr(up, "source_at_tag", _no_worktree)
    for name in ("carameli", "ibkr_trader"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "DEVKIT_VERSION").write_text("v0.5.2\n", encoding="utf-8")
    ws = checkouts_root(tmp_path, "carameli", "ibkr_trader")
    assert up.main(["--all", "--yes", "--root", str(ws), "--devkit", str(tmp_path)]) == 1
    assert seen == ["carameli", "ibkr_trader"]


def test_the_run_reports_the_worst_outcome(tmp_path, monkeypatch):
    """A failure mid-flight (2) outranks a refusal (1), which outranks a clean run:
    the exit code is what a scheduled invocation alerts on."""
    monkeypatch.setattr(up, "latest_tag", lambda _devkit: "v0.5.3")
    monkeypatch.setattr(up, "source_at_tag", _no_worktree)
    codes = iter([1, 2])
    monkeypatch.setattr(up, "upgrade_one", lambda *_a, **_kw: up.Outcome("stub", next(codes)))
    for name in ("carameli", "ibkr_trader"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "DEVKIT_VERSION").write_text("v0.5.2\n", encoding="utf-8")
    ws = checkouts_root(tmp_path, "carameli", "ibkr_trader")
    assert up.main(["--all", "--yes", "--root", str(ws), "--devkit", str(tmp_path)]) == 2


def test_one_source_worktree_serves_the_whole_run(tmp_path, monkeypatch):
    """Every project adopts the same revision, so checking it out once per project
    would pay the clone cost N times for one tree."""
    monkeypatch.setattr(up, "latest_tag", lambda _devkit: "v0.5.3")
    built: list[str] = []

    @contextlib.contextmanager
    def counting_source(_devkit, tag):
        built.append(tag)
        yield tmp_path / "src"

    monkeypatch.setattr(up, "source_at_tag", counting_source)
    monkeypatch.setattr(up, "upgrade_one", done())
    for name in ("carameli", "ibkr_trader"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "DEVKIT_VERSION").write_text("v0.5.2\n", encoding="utf-8")
    ws = checkouts_root(tmp_path, "carameli", "ibkr_trader")
    assert up.main(["--all", "--yes", "--root", str(ws), "--devkit", str(tmp_path)]) == 0
    assert built == ["v0.5.3"]


def test_a_dry_run_still_reports_a_refusal(tmp_path, monkeypatch):
    """A dry run is how a scheduled check asks whether the release *could* be adopted.
    Exiting 0 over a project parked on a task branch answers "all clear" for the one
    state that is not."""
    monkeypatch.setattr(up, "latest_tag", lambda _devkit: "v0.5.3")
    monkeypatch.setattr(up, "upgrade_one", done(1))
    (tmp_path / "carameli").mkdir()
    (tmp_path / "carameli" / "DEVKIT_VERSION").write_text("v0.5.2\n", encoding="utf-8")
    ws = checkouts_root(tmp_path, "carameli")
    assert up.main(["--all", "--root", str(ws), "--devkit", str(tmp_path)]) == 1


def test_a_dry_run_never_builds_a_source_worktree(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(up, "latest_tag", lambda _devkit: "v0.5.3")
    monkeypatch.setattr(
        up, "source_at_tag", lambda *_a: pytest.fail("a dry run pulled from somewhere")
    )
    monkeypatch.setattr(up, "upgrade_one", done())
    (tmp_path / "carameli").mkdir()
    (tmp_path / "carameli" / "DEVKIT_VERSION").write_text("v0.5.2\n", encoding="utf-8")
    ws = checkouts_root(tmp_path, "carameli")
    assert up.main(["--all", "--root", str(ws), "--devkit", str(tmp_path)]) == 0
    assert "Dry run" in capsys.readouterr().out


def ahead(tmp_path, monkeypatch, *names):
    """A workspace where every named checkout vendored a release devkit lacks."""
    monkeypatch.setattr(up, "latest_tag", lambda _devkit: "v0.7.0")
    monkeypatch.setattr(up, "release_tags", lambda _devkit: ["v0.7.0", "v0.6.0"])
    monkeypatch.setattr(up, "commit_for", lambda _devkit, _rev: RELEASE_COMMIT)
    stamps_on_main(monkeypatch)
    for name in names:
        (tmp_path / name).mkdir()
        (tmp_path / name / "DEVKIT_VERSION").write_text("1234567\n", encoding="utf-8")
        receipt(tmp_path / name, "v0.8.0")
    return checkouts_root(tmp_path, *names)


# The backwards refusal itself moved into `upgrade_one`, where it reads the box rather
# than the checkout — see `test_the_backwards_check_reads_the_box_not_the_checkout`. It
# costs a box now instead of a file read, which is the deliberate trade: the file read
# was answering about whatever branch the checkout was parked on. What `main` still owes
# it is aggregation, and that is what these two pin.


def refuses_backwards(name, *_a, **_kw):
    """An `upgrade_one` that refuses one project the way the box tier really would."""
    if name == "carameli":
        return up.Outcome(name, 1, f"upgrade: {name} -- vendored devkit v0.8.0, no tag for it")
    return up.Outcome(name, 0)


def test_the_backwards_refusal_reaches_the_artifact(tmp_path, monkeypatch):
    """A `--all` interleaves several checkouts' lines, so a refusal that is only
    printed is one that scrolls away. `logs/upgrade.log` is what the next reader has."""
    monkeypatch.setattr(up, "upgrade_one", refuses_backwards)
    monkeypatch.setattr(up, "source_at_tag", _no_worktree)
    ws = ahead(tmp_path, monkeypatch, "carameli")
    assert up.main(["--all", "--yes", "--root", str(ws), "--devkit", str(tmp_path)]) == 1
    written = (up.REPO_ROOT / up.ARTIFACT).read_text(encoding="utf-8")
    assert "carameli" in written and "v0.8.0" in written


def test_a_project_ahead_does_not_stop_the_ones_behind(tmp_path, monkeypatch):
    """The `--all` contract, extended to the new refusal: independent repos, and the
    one release the others are missing is not held up by the one that is ahead."""
    upgraded_names: list[str] = []

    def upgrade(name, *args, **kwargs):
        outcome = refuses_backwards(name, *args, **kwargs)
        if outcome.code == 0:
            upgraded_names.append(name)
        return outcome

    monkeypatch.setattr(up, "source_at_tag", _no_worktree)
    monkeypatch.setattr(up, "upgrade_one", upgrade)
    ws = ahead(tmp_path, monkeypatch, "carameli")
    (tmp_path / "ibkr_trader").mkdir()
    (tmp_path / "ibkr_trader" / "DEVKIT_VERSION").write_text("1234567\n", encoding="utf-8")
    receipt(tmp_path / "ibkr_trader", "v0.6.0")
    REGISTERED[:] = ["carameli", "ibkr_trader"]
    assert up.main(["--all", "--yes", "--root", str(ws), "--devkit", str(tmp_path)]) == 1
    assert upgraded_names == ["ibkr_trader"]


@contextlib.contextmanager
def _no_worktree(_devkit, _tag):
    """Stands in for `source_at_tag` when the test does not care about the source."""
    yield None


def test_the_tag_source_is_a_bare_tree_whose_cleanup_cannot_fail_the_pass(tmp_path, monkeypatch):
    """d47965d9: the worktree hook gave the throwaway tag tree a `.venv` -- a `uv sync`
    per adoption pass, for a tree that is only read -- and a `.pyd` in it still held
    open made the temp directory's cleanup raise, which exited the whole pass 1 after
    v0.11.27 was already released. The hook's own opt-out keeps the tree bare, and a
    directory that will not delete is left in %TEMP% rather than failing every project."""
    calls: list[tuple[list[str], dict]] = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, "", "")

    made: dict = {}
    real = up.tempfile.TemporaryDirectory

    def recording(**kwargs):
        made.update(kwargs)
        return real(dir=tmp_path, prefix=kwargs.get("prefix"))

    monkeypatch.setattr(up.subprocess, "run", fake_run)
    monkeypatch.setattr(up.tempfile, "TemporaryDirectory", recording)
    with up.source_at_tag(tmp_path, "v0.11.27") as path:
        assert path.name == "v0.11.27"
    add, remove = calls
    assert add[0][3:5] == ["worktree", "add"] and remove[0][3:5] == ["worktree", "remove"]
    assert add[1]["env"][up.SKIP_PROVISION_VAR] == "1"
    assert made["ignore_cleanup_errors"] is True


# --- the pull is self-modifying ----------------------------------------------
#
# `scripts/sync-devkit.py` is itself a MANIFEST entry, so one pass runs the *old*
# release's file list. v0.7.0 added seven entries and retired three; a single pull
# moved 17 files, reported success, and left those ten -- and the only thing that
# noticed was the `devkit-drift` pre-commit hook failing `git commit` afterwards, in
# three consumers at once.


def fake_pull(writes: list[str], returncode: int = 0):
    """A `--pull` stand-in that rewrites the vendored puller with `writes[i]` per pass.

    A repeated entry is what convergence looks like from here: the file the pull would
    write is the file already on disk, so the next pass has nothing left to change.
    """
    calls: list[str] = []

    def pull(project, _source):
        text = writes[min(len(calls), len(writes) - 1)]
        calls.append(text)
        target = project / up.SYNC_SCRIPT
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return subprocess.CompletedProcess(["pull"], returncode, stdout="pulled", stderr="refused")

    return pull


def vendored(root, text: str):
    """Put a copy of the puller in `root`, the way a consumer carries one."""
    target = root / up.SYNC_SCRIPT
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return root


def test_a_release_that_grew_the_manifest_is_pulled_twice(tmp_path):
    """The second pass is the one that runs the new MANIFEST. Without it the entries
    the release *added* are not in the list being copied, and nothing says so."""
    project = vendored(tmp_path, "MANIFEST = old")
    runs, divergence = up.pull_to_fixpoint(
        project, tmp_path / "src", pull=fake_pull(["MANIFEST = new"])
    )
    assert len(runs) == 2
    assert divergence == ""


def test_a_pull_that_leaves_the_puller_alone_runs_once(tmp_path):
    """The common case -- a release that changed no MANIFEST entry -- must not pay for
    a second full copy of the tree."""
    project = vendored(tmp_path, "MANIFEST = same")
    pull = fake_pull(["MANIFEST = same"])
    runs, divergence = up.pull_to_fixpoint(project, tmp_path / "src", pull=pull)
    assert (len(runs), divergence) == (1, "")


def test_a_refused_pull_is_not_retried(tmp_path):
    """Re-running a refusal only refuses again, and the second one is not news."""
    project = vendored(tmp_path, "MANIFEST = old")
    pull = fake_pull(["a", "b", "c"], returncode=1)
    runs, divergence = up.pull_to_fixpoint(project, tmp_path / "src", pull=pull)
    assert (len(runs), divergence) == (1, "")


def misread_pull(refusals: int):
    """A vendored puller that calls its tagged source untagged `refusals` times."""
    calls: list[int] = []

    def pull(_project, _source):
        calls.append(1)
        if len(calls) <= refusals:
            said = "sync-harness: C:/tmp/v0.11.172 HEAD is not tagged. A consumer pins"
            return subprocess.CompletedProcess(["pull"], 2, stdout="", stderr=said)
        return subprocess.CompletedProcess(["pull"], 0, stdout="pulled", stderr="")

    return pull


def test_a_release_tree_called_untagged_is_pulled_again(tmp_path):
    """73d0dec1: `source_at_tag` cut the tree at the tag, so that refusal is a git call
    the project's own older puller lost, and it failed the whole release run."""
    project = vendored(tmp_path, "MANIFEST = same")
    runs, divergence = up.pull_to_fixpoint(project, tmp_path / "src", pull=misread_pull(1))
    assert ([run.returncode for run in runs], divergence) == ([2, 0], "")


def test_a_release_tree_always_called_untagged_is_reported(tmp_path):
    project = vendored(tmp_path, "MANIFEST = same")
    runs, divergence = up.pull_to_fixpoint(project, tmp_path / "src", pull=misread_pull(99))
    assert ([run.returncode for run in runs], divergence) == ([2] * up.MAX_PULL_PASSES, "")


def test_a_puller_that_never_settles_is_reported_rather_than_looped(tmp_path):
    """Two repos that disagree about the manifest would pull forever. Three passes is
    already one more than a real upgrade needs."""
    project = vendored(tmp_path, "start")
    pull = fake_pull(["a", "b", "c", "d"])
    runs, divergence = up.pull_to_fixpoint(project, tmp_path / "src", pull=pull)
    assert len(runs) == up.MAX_PULL_PASSES
    assert "do not agree on what the MANIFEST is" in divergence


def test_a_project_with_no_vendored_puller_reads_as_empty(tmp_path):
    """`puller_bytes` is a comparison, not an assertion: an absent file is a
    value, so a project that has never vendored does not crash the fixpoint."""
    assert up.puller_bytes(tmp_path) == up.puller_bytes(tmp_path / "other")


def test_a_release_that_grew_only_the_manifest_module_is_pulled_twice(tmp_path):
    """c45826ad: v0.11.28 added `.claude/fixer.md` to `devkit_manifest.py` and left
    `sync-devkit.py` byte-identical, so one pull ran the old list and every adoption
    stopped on `DRIFT .claude/fixer.md`."""
    project = vendored(tmp_path, "from devkit_manifest import MANIFEST")
    (project / "scripts" / "devkit_manifest.py").write_text("MANIFEST = old", encoding="utf-8")
    calls: list[int] = []

    def pull(root, _source):
        calls.append(1)
        (root / "scripts" / "devkit_manifest.py").write_text("MANIFEST = new", encoding="utf-8")
        return subprocess.CompletedProcess(["pull"], 0, stdout="pulled", stderr="")

    runs, divergence = up.pull_to_fixpoint(project, tmp_path / "src", pull=pull)
    assert (len(runs), divergence) == (2, "")


def test_the_puller_is_every_file_the_pull_runs_its_list_from():
    """`sync-devkit.py` imports its `MANIFEST` by that module name; the fixpoint must
    watch the same file, or a list-only release is pulled once."""
    source = (REPO_ROOT / up.SYNC_SCRIPT).read_text(encoding="utf-8")
    assert "import devkit_manifest as _lists" in source
    assert "scripts/devkit_manifest.py" in up.PULLER and up.SYNC_SCRIPT in up.PULLER


# --- the drift check runs here, not at commit time ---------------------------


def upgraded(tmp_path, monkeypatch, git, *, runs, divergence="", check=None):
    """Drive `upgrade_one` past the box tier, with the pull's result supplied."""
    run = BoxRun(tmp_path, monkeypatch)
    monkeypatch.setattr(up.sweep, "git_for", lambda _project: git)
    monkeypatch.setattr(up, "pull_to_fixpoint", lambda *_a, **_kw: (runs, divergence))
    monkeypatch.setattr(
        up, "verify_pull", lambda *_a: check or subprocess.CompletedProcess(["check"], 0, "", "")
    )
    return up.upgrade_one(
        "carameli", tmp_path / "checkout", "v0.7.0", tmp_path / "src", tmp_path
    ), run


def test_drift_the_pull_left_is_refused_before_the_commit_gate_sees_it(tmp_path, monkeypatch):
    """This is the failure as it actually happened: the commit ran, the `devkit-drift`
    hook rejected it, and the operator got a hook id instead of a file list. Checking
    here reports it where the tree that caused it is still the subject."""
    git = RecordingGit()
    outcome, _ = upgraded(
        tmp_path,
        monkeypatch,
        git,
        runs=[subprocess.CompletedProcess(["pull"], 0, "moved 17 file(s)", "")],
        check=subprocess.CompletedProcess(
            ["check"], 1, "DRIFT   scripts/hooks/codex-hook-adapter.py", ""
        ),
    )
    assert outcome.code == 2
    assert "codex-hook-adapter" in outcome.detail
    assert not any(step[0] == "commit" for step in git.calls)


def test_a_divergent_pull_leaves_its_evidence_in_the_box(tmp_path, monkeypatch):
    """Unlike a refused pull, this one already copied files. The box holding a
    half-adopted tree *is* the evidence, and it survives for someone to look at --
    where the old flow had to be talked out of deleting the branch under it."""
    git = RecordingGit()
    outcome, _ = upgraded(
        tmp_path,
        monkeypatch,
        git,
        runs=[subprocess.CompletedProcess(["pull"], 0, "moved 17 file(s)", "")],
        divergence="never settled",
    )
    assert outcome.code == 2
    assert not any(step[:2] == ("branch", "-d") for step in git.calls)


# --- a fixer hook is not a refusal -------------------------------------------


class CommitGit:
    """A git whose `commit` fails, optionally rewriting the tree as a hook would."""

    def __init__(self, statuses: list[str], commit_codes: list[int]):
        self.statuses = statuses
        self.commit_codes = iter(commit_codes)
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, *args: str):
        self.calls.append(args)
        if args[0] == "status":
            # One reading per call, holding the last, so a test spells out the tree as
            # the sequence of states the commit attempts walk it through.
            text = self.statuses[0] if len(self.statuses) == 1 else self.statuses.pop(0)
            return subprocess.CompletedProcess(["git", *args], 0, text, "")
        code = next(self.commit_codes, 0) if args[0] == "commit" else 0
        return subprocess.CompletedProcess(["git", *args], code, "", "hook said no")


def test_a_hook_that_rewrote_the_tree_gets_one_more_commit():
    """`sync-codex` remirrored `.claude/skills/` and failed a commit that had nothing
    wrong with it. Staging the result and committing again is the whole convention."""
    git = CommitGit(["M  a.py\n", "MM a.py\n", ""], [1, 0])
    result, retried = up.commit_with_hook_retry(git, "Adopt devkit v0.7.0")
    assert (result.returncode, retried) == (0, True)
    assert git.calls.count(("add", "-A")) == 1
    assert [step for step in git.calls if step[0] == "commit"] != []


def test_a_gate_that_refused_is_not_committed_over():
    """A lint error the formatter cannot fix leaves the tree untouched. Retrying it
    fails identically and reports the same thing twice."""
    git = CommitGit(["M  a.py\n"], [1, 1])
    result, retried = up.commit_with_hook_retry(git, "Adopt devkit v0.7.0")
    assert (result.returncode, retried) == (1, False)
    assert ("add", "-A") not in git.calls
    assert len([step for step in git.calls if step[0] == "commit"]) == 1


def test_a_commit_that_worked_is_never_retried():
    git = CommitGit(["M  a.py\n", ""], [0])
    result, retried = up.commit_with_hook_retry(git, "Adopt devkit v0.7.0")
    assert (result.returncode, retried) == (0, False)
    assert len([step for step in git.calls if step[0] == "commit"]) == 1


def test_the_pre_commit_store_is_healed_before_the_first_commit(capsys):
    """data-lake and sports_betting failed at `git commit` on 2026-09-28: a clone an
    elevated session made was unreadable to the unelevated run. The heal is what lets
    pre-commit clone it again, so it has to come before the commit, and say so."""
    order: list[str] = []
    git = CommitGit(["M  a.py\n"], [0])

    def heal():
        order.append("heal" if not git.calls else "late")
        return ["https://github.com/pre-commit/pre-commit-hooks@v6.0.0 (x)"]

    up.commit_with_hook_retry(git, "Adopt devkit v0.7.0", heal=heal)

    assert order == ["heal"]
    assert "pre-commit-hooks@v6.0.0" in capsys.readouterr().out


def test_a_hook_that_wrote_new_files_past_a_passing_commit_is_amended_in():
    """pre-commit fails a hook only for rewriting a tracked file, so `sync-codex`
    mirroring a new skill into `.agents/skills/` passed, and the adoption commit landed
    without the mirror its own `codex-sync` gate then demanded (38836107)."""
    git = CommitGit(
        ["A  .claude/skills/go-nuts/SKILL.md\n", "?? .agents/skills/go-nuts/\n", ""], [0, 0]
    )
    result, retried = up.commit_with_hook_retry(git, "Adopt devkit v0.7.0")
    assert (result.returncode, retried) == (0, True)
    commits = [step for step in git.calls if step[0] in ("add", "commit")]
    assert commits == [
        ("commit", "-m", "Adopt devkit v0.7.0"),
        ("add", "-A"),
        ("commit", "--amend", "--no-edit"),
    ]


def test_an_amend_the_hooks_refuse_is_reported_as_the_failure():
    git = CommitGit(["A  a.py\n", "?? b.py\n"], [0, 1])
    result, retried = up.commit_with_hook_retry(git, "Adopt devkit v0.7.0")
    assert (result.returncode, retried) == (1, True)


def test_a_retried_commit_that_left_new_files_is_amended_too():
    git = CommitGit(["M  a.py\n", "MM a.py\n", "?? b.py\n", ""], [1, 0, 0])
    result, retried = up.commit_with_hook_retry(git, "Adopt devkit v0.7.0")
    assert (result.returncode, retried) == (0, True)
    assert git.calls[-1] == ("commit", "--amend", "--no-edit")


def test_the_rewrite_is_detected_by_the_status_code_not_the_path_list():
    """A fixer rewrites files that were *already staged*, so the set of changed paths
    is identical afterwards and only the porcelain code moves. Comparing the parsed
    paths reports "nothing changed" for the one event this exists to detect."""
    git = CommitGit(["M  a.py\n", "MM a.py\n"], [1, 0])
    assert up.changed_paths(git) == up.changed_paths(git)  # same path, both readings
    git = CommitGit(["M  a.py\n", "MM a.py\n", ""], [1, 0])
    _result, retried = up.commit_with_hook_retry(git, "Adopt devkit v0.7.0")
    assert retried


# --- a push the transport lost is pushed again --------------------------------


class PushGit:
    """A git whose `push` answers each attempt from `answers`, in order."""

    def __init__(self, answers: list[tuple[int, str]]):
        self.answers = iter(answers)
        self.calls: list[tuple[str, ...]] = []
        self.skipped: list[list[str]] = []

    def __call__(self, *args: str, env=None):
        self.calls.append(args)
        self.skipped.append((env or {}).get("SKIP", "").split(","))
        code, err = next(self.answers)
        return subprocess.CompletedProcess(["git", *args], code, "", err)


A1EDC2F7 = (
    "fatal: unable to access 'https://github.com/alexandrec90/social-scraper.git/': "
    "The requested URL returned error: 403"
)


def test_a_push_the_transport_lost_is_pushed_again():
    """a1edc2f7: the v0.11.35 adoption lost roguelike and social-scraper to a 403 a minute
    after carameli's push went through, and both answered again within minutes. The
    release job failed, and no pass retries an adoption once the tag exists."""
    git, slept = PushGit([(128, A1EDC2F7), (0, "")]), []
    pushed = up.push_with_retry(git, "agent/auto/x", sleep=slept.append)
    assert pushed.returncode == 0
    assert git.calls == [("push", "-u", "origin", "agent/auto/x")] * 2
    assert slept == [up.PUSH_WAITS[0]]


def test_a_push_the_transport_keeps_losing_fails_with_gits_own_words():
    git, slept = PushGit([(128, A1EDC2F7)] * (len(up.PUSH_WAITS) + 1)), []
    pushed = up.push_with_retry(git, "b", sleep=slept.append)
    assert pushed.returncode == 128 and "403" in pushed.stderr
    assert slept == list(up.PUSH_WAITS)


@pytest.mark.parametrize(
    "refusal",
    [
        " ! [rejected]        b -> b (non-fast-forward)",
        "error: failed to push some refs to 'origin'",
        " ! [remote rejected] b -> b (protected branch hook declined)",
    ],
)
def test_a_push_the_remote_or_a_hook_refused_is_not_retried(refusal):
    """A judgment, not a lost connection: pushing it again gets the same answer."""
    git, slept = PushGit([(1, refusal)]), []
    assert up.push_with_retry(git, "b", sleep=slept.append).returncode == 1
    assert len(git.calls) == 1 and slept == []


@pytest.mark.parametrize(
    ("errors", "slept", "error"),
    [
        ([""], 0, ""),
        (["HTTP 500 (https://api.github.com/x)", ""], 1, ""),
        (["HTTP 502: Server Error"] * 3, 2, "HTTP 502: Server Error"),
        (["HTTP 422: refused"], 0, "HTTP 422: refused"),
    ],
)
def test_an_adoption_pr_is_asked_for_again_only_while_github_fails(
    monkeypatch, errors, slept, error
):
    answers, waits = list(errors), []
    monkeypatch.setattr(up.sweep, "ensure_pr", lambda gh, plan: ("", False, answers.pop(0)))
    answer = up.open_pr_with_retry(None, up.sweep.Plan(), sleep=waits.append)
    assert answer[2] == error
    assert waits == list(up.PUSH_WAITS[:slept]) and answers == []


def test_an_artifact_waits_only_on_github_when_every_checkout_is_its_outage():
    """8a1e0b41: six adoption PRs GitHub would not open were filed as a failed job."""

    def body(*details, release=False):
        outcomes = [up.Outcome(f"p{i}", 2, text) for i, text in enumerate(details)]
        if release:
            outcomes.insert(0, up.Outcome(up.RELEASE_SCOPED, 1, "cut a release"))
        return up.artifact_body("v0.11.101", False, outcomes)

    outage = f"upgrade: x -- {up.PR_FAILED}HTTP 500 (https://api.github.com/labels)"
    assert up.waits_only_on_github(body(outage, outage))
    assert up.waits_only_on_github(body(outage, release=True))
    assert not up.waits_only_on_github(body(outage, "upgrade: y -- the pull refused"))
    assert not up.waits_only_on_github(body(f"upgrade: x -- {up.PR_FAILED}HTTP 422: no"))
    assert not up.waits_only_on_github(body("upgrade: x -- FAILED at `git push`\nHTTP 500"))
    assert not up.waits_only_on_github(body(release=True))
    assert not up.waits_only_on_github("")


def test_every_adoption_push_skips_the_local_gate():
    """1720b7f4: v0.11.76's adoption stopped at `git push` in two consumers. The pre-push
    gate ran the whole suite in a box with no stack, which productivity-tracker's
    Postgres tests cannot pass, and homelab's went red on a run nothing reproduced. CI
    judges the PR, so the push skips the gate as every other unattended push does, and
    a retry after a lost connection must not bring it back."""
    git = PushGit([(128, A1EDC2F7), (0, "")])
    assert up.push_with_retry(git, "b", sleep=lambda _s: None).returncode == 0
    assert len(git.skipped) == 2
    assert all(up.release.SKIP_PUSH_GATE in skipped for skipped in git.skipped)


def test_an_adoption_push_keeps_a_skip_the_caller_set(monkeypatch):
    """`SKIP` is pre-commit's list, so a hook the operator skipped stays skipped."""
    monkeypatch.setenv("SKIP", "ruff")
    git = PushGit([(0, "")])
    up.push_with_retry(git, "b", sleep=lambda _s: None)
    assert git.skipped == [["ruff", up.release.SKIP_PUSH_GATE]]


@pytest.mark.parametrize(
    ("stdout", "stderr", "said"),
    [
        ("the hook's reason\n", "error: refused\n", "the hook's reason\nerror: refused"),
        ("", "error: refused\n", "error: refused"),
        ("the hook's reason\n", "", "the hook's reason"),
        (None, None, ""),
        ("  \n", "\n", ""),
    ],
)
def test_said_by_keeps_both_streams_with_gits_error_last(stdout, stderr, said):
    done = subprocess.CompletedProcess(["git"], 1, stdout, stderr)
    assert up.said_by(done) == said


def test_a_refused_push_reports_what_the_hook_printed(tmp_path, monkeypatch):
    """1720b7f4 again: git puts a pre-push hook's output on stdout and only its own
    `error: failed to push some refs` on stderr, so `stderr or stdout` kept the one line
    that says nothing, and homelab's reason was gone when the box's next run passed."""
    run = BoxRun(tmp_path, monkeypatch)
    hook = "run-tests: FAILED -- details in logs/test-failures.log"
    refused = "error: failed to push some refs to 'origin'"

    def git(*args, env=None):
        said = (hook, refused) if args[0] == "push" else ("", "")
        return subprocess.CompletedProcess(["git", *args], int(args[0] == "push"), *said)

    monkeypatch.setattr(up.sweep, "git_for", lambda _p: git)
    outcome = run.run(tmp_path)
    assert outcome.code == 2
    assert hook in outcome.detail and refused in outcome.detail
    assert outcome.detail.rstrip().endswith(refused), "log-wrap reads the cause off the end"


def refusing_git(calls):
    rejected = "! [rejected] b -> b (non-fast-forward)\nerror: failed to push some refs to 'origin'"

    def git(*args, env=None):
        calls.append(args)
        refused = args[0] == "push"
        return subprocess.CompletedProcess(
            ["git", *args], int(refused), "", rejected if refused else ""
        )

    return git


def test_a_push_refused_because_another_run_opened_the_pr_is_not_a_failure(
    tmp_path, monkeypatch, capsys
):
    """719f7002: `fix_release.py`'s `--all` after v0.11.111 and the 03:00 schedule both
    judged host-scripts and tvshell stale; the first opened #29 and #57, and the second's
    push of the same branch was rejected as non-fast-forward and failed the job. The
    release was up for adoption, which is what the run reports instead -- and no PR is
    opened a second time."""
    run = BoxRun(tmp_path, monkeypatch)
    calls: list = []
    monkeypatch.setattr(up.sweep, "git_for", lambda _p: refusing_git(calls))
    open_pr = {
        "number": 29,
        "headRefName": f"{up.upgrade_branch_stem('v0.8.0')}1201",
        "url": "u/29",
    }
    monkeypatch.setattr(up.sweep, "gh_for", lambda _p: gh_listing([open_pr]))
    outcome = run.run(tmp_path)
    assert outcome == up.Outcome("data-lake", 0)
    assert "already up for adoption in #29 u/29" in capsys.readouterr().out
    assert run.pr_plans == []


RETIRED = (
    "[devkit branch policy] commit blocked: branch 'agent/auto/devkit-upgrade-v0-11-113-1202' "
    "is permanently retired because its PR merged (https://github.com/o/tvshell/pull/59)."
)


def refusing_commit_git(*args, env=None):
    """A box whose commit the branch policy refuses as a retired name."""
    refused = args[0] == "commit"
    return subprocess.CompletedProcess(["git", *args], int(refused), "", RETIRED if refused else "")


def test_commit_adoption_refused_because_another_runs_pr_merged_is_not_a_failure(
    tmp_path, monkeypatch, capsys
):
    """83ea3d07: two overlapping `--all` runs both judged tvshell stale; the first's #59
    opened at 06:08 and merged at 06:10 under the direct flow, retiring the branch name
    the second run then cut, and the second run's commit was refused at 06:11 and
    failed the job. origin/main carries the release, so the run says so instead."""
    run = BoxRun(tmp_path, monkeypatch)
    monkeypatch.setattr(up.sweep, "git_for", lambda _p: refusing_commit_git)
    monkeypatch.setattr(up, "commit_with_hook_retry", lambda g, m: (g("commit", "-m", m), False))
    monkeypatch.setattr(up, "commit_for", lambda src, rev: f"sha-of-{src.name}-{rev}")
    asked: list = []
    monkeypatch.setattr(
        up, "is_current_on_remote", lambda project, sha: asked.append((project, sha)) or True
    )
    outcome = run.run(tmp_path)
    assert outcome == up.Outcome("data-lake", 0)
    assert asked == [(tmp_path / "checkout", "sha-of-src-HEAD")]
    assert "already adopted on the default branch" in capsys.readouterr().out
    assert run.pr_plans == []


def test_a_refused_commit_with_the_release_nowhere_still_fails(tmp_path, monkeypatch):
    """The other half: no open PR and origin/main still behind, so the refusal is the
    failure it always was, the policy's words in the detail."""
    run = BoxRun(tmp_path, monkeypatch)
    monkeypatch.setattr(up.sweep, "git_for", lambda _p: refusing_commit_git)
    monkeypatch.setattr(up, "commit_with_hook_retry", lambda g, m: (g("commit", "-m", m), False))
    monkeypatch.setattr(up, "is_current_on_remote", lambda *_a: False)
    outcome = run.run(tmp_path)
    assert outcome.code == 2
    assert "FAILED at `git commit` (a gate refused it)" in outcome.detail
    assert "permanently retired" in outcome.detail


def test_commit_adoption_is_silent_once_committed(tmp_path, monkeypatch):
    """None hands `upgrade_one` on to the push; nothing is asked of GitHub or origin."""
    monkeypatch.setattr(up, "commit_with_hook_retry", lambda g, m: (g("commit", "-m", m), False))
    monkeypatch.setattr(up, "landed_meanwhile", lambda *a: pytest.fail(f"asked {a}"))
    git = RecordingGit()
    assert up.commit_adoption("data-lake", tmp_path, "v0.8.0", git, "Adopt", tmp_path) is None
    assert git.calls == [("commit", "-m", "Adopt")]


def test_landed_meanwhile_asks_the_open_pr_first_and_the_merge_only_with_a_source(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(up, "open_adoption_pr", lambda *_a: "#7 u/7")
    assert (
        up.landed_meanwhile(tmp_path, "v1.0.0")
        == "devkit v1.0.0 is already up for adoption in #7 u/7"
    )
    monkeypatch.setattr(up, "open_adoption_pr", lambda *_a: "")
    monkeypatch.setattr(up, "is_current_on_remote", lambda *_a: True)
    assert up.landed_meanwhile(tmp_path, "v1.0.0") == ""
    monkeypatch.setattr(up, "commit_for", lambda *_a: "abc1234")
    assert up.landed_meanwhile(tmp_path, "v1.0.0", tmp_path / "src") == (
        "devkit v1.0.0 is already adopted on the default branch"
    )
    monkeypatch.setattr(up, "is_current_on_remote", lambda *_a: False)
    assert up.landed_meanwhile(tmp_path, "v1.0.0", tmp_path / "src") == ""


@pytest.fixture
def two_pcs(tmp_path, monkeypatch):
    """Two checkouts of one bare origin, as one project on two machines, each in a projects
    root of its own, with real claims and the adoption landed nowhere."""
    origin = tmp_path / "origin.git"
    made = [["git", "init", "-q", "--bare", str(origin)]]
    checkouts = tmp_path / "pc-a" / "photolab", tmp_path / "pc-b" / "photolab"
    for checkout in checkouts:
        made.append(["git", "init", "-q", str(checkout)])
        made.append(["git", "-C", str(checkout), "remote", "add", "origin", str(origin)])
    for command in made:
        subprocess.run(command, capture_output=True, text=True, check=True)
    monkeypatch.setattr(up.job_claims, "claim", REAL_CLAIM)
    monkeypatch.setattr(up.job_claims, "release", REAL_RELEASE)
    monkeypatch.setattr(up, "landed_meanwhile", lambda *_a: "")
    return checkouts


def adopting(monkeypatch, project, host, adopt, tag="v0.11.170"):
    """`adopt_claimed` of `project` as `host` would run it, `adopt` being the adoption."""
    monkeypatch.setattr(up.harness_events, "host_name", lambda: host)
    monkeypatch.setattr(up, "upgrade_one", lambda *_a: adopt())
    return up.adopt_claimed("photolab", project, tag)


def test_only_one_pc_adopts_a_release_in_a_project(two_pcs, monkeypatch, capsys):
    """f6062add: two PCs' `--all` runs overlapped on v0.11.170 and each opened an "Adopt
    devkit" PR in five projects (photolab #132 and #133), because the second looked for a
    PR while the first was still pulling. It now cuts no box, and does not fail."""
    a, b = two_pcs
    ran: list[str] = []

    def on_b():
        ran.append("b")
        return up.Outcome("photolab", 0)

    def on_a():
        ran.append("a")
        assert adopting(monkeypatch, b, "pc-b", on_b) == up.Outcome("photolab", 0)
        assert ran == ["a"], "pc-b adopted beside pc-a"
        adopting(monkeypatch, b, "pc-b", on_b, tag="v0.11.171")
        assert ran == ["a", "b"], "another release is another claim"
        monkeypatch.setattr(up.harness_events, "host_name", lambda: "pc-a")
        return up.Outcome("photolab", 0)

    assert adopting(monkeypatch, a, "pc-a", on_a).code == 0
    assert "pc-a is already adopting devkit v0.11.170" in capsys.readouterr().out


def test_only_one_run_on_a_pc_adopts_a_release_in_a_project(two_pcs, monkeypatch, capsys):
    """v0.11.173 was adopted twice in six projects (data-lake #231 and #232) after the claim
    above shipped: two runs on one PC share it, and the second's branch is the first's with
    -2, so no commit or push was refused."""
    a, _ = two_pcs
    ran: list[str] = []

    def second():
        ran.append("second")
        return up.Outcome("photolab", 0)

    def first():
        ran.append("first")
        assert adopting(monkeypatch, a, "pc-a", second) == up.Outcome("photolab", 0)
        assert ran == ["first"], "the second run adopted beside the first"
        adopting(monkeypatch, a, "pc-a", second, tag="v0.11.171")
        assert ran == ["first", "second"], "another release is another adoption"
        return up.Outcome("photolab", 0)

    assert adopting(monkeypatch, a, "pc-a", first).code == 0
    said = capsys.readouterr().out
    assert "another run on this PC is already adopting devkit v0.11.170" in said
    adopting(monkeypatch, a, "pc-a", second)
    assert ran == ["first", "second", "second"], "the lock went back with the first run"


def test_a_lock_that_cannot_be_made_does_not_hold_the_adoption(two_pcs, monkeypatch):
    a, _ = two_pcs
    (a.parent / up.worktree.BOXES_DIR_NAME).write_text("a file, not a folder", encoding="utf-8")
    assert adopting(monkeypatch, a, "pc-a", done(1)).code == 1


def test_an_adoption_gives_its_claim_back_however_it_ends(two_pcs, monkeypatch):
    a, b = two_pcs

    def dies():
        raise OSError("boom")

    failed = up.Outcome("photolab", 2, "the pull refused")
    assert adopting(monkeypatch, a, "pc-a", lambda: failed) == failed
    with pytest.raises(OSError, match="boom"):
        adopting(monkeypatch, a, "pc-a", dies)
    assert adopting(monkeypatch, b, "pc-b", done(1)).code == 1, "pc-b had its turn"


def test_a_run_that_won_the_claim_after_the_other_finished_adopts_nothing(
    two_pcs, monkeypatch, capsys
):
    """homelab #131 opened 27 seconds after #130 merged: by then the first run holds no
    claim, so the winner asks what landed since its run judged the project stale."""
    a, b = two_pcs
    asked: list = []
    said = "devkit v0.11.170 is already adopted on the default branch"
    monkeypatch.setattr(up, "landed_meanwhile", lambda *args: asked.append(args) or said)

    def refuse():
        pytest.fail("adopted a release that had landed")

    assert adopting(monkeypatch, a, "pc-a", refuse) == up.Outcome("photolab", 0)
    assert asked == [(a, "v0.11.170", None)]
    assert said in capsys.readouterr().out
    monkeypatch.setattr(up, "landed_meanwhile", lambda *_a: "")
    assert adopting(monkeypatch, b, "pc-b", done(1)).code == 1, "the claim was given back"


def test_a_claim_that_cannot_be_made_does_not_hold_the_adoption(two_pcs, monkeypatch, capsys):
    a, _ = two_pcs
    gone = str(a.parent / "gone.git")
    subprocess.run(["git", "-C", str(a), "remote", "set-url", "origin", gone], check=True)
    assert adopting(monkeypatch, a, "pc-a", done(1)).code == 1
    assert "could not claim" in capsys.readouterr().out


def test_the_run_adopts_only_through_the_claim(tmp_path, monkeypatch, capsys):
    """`main` with the claim held elsewhere: the project is judged stale and left alone."""
    monkeypatch.setattr(up, "latest_tag", lambda _devkit: "v0.5.3")
    stamps_on_main(monkeypatch)
    monkeypatch.setattr(up, "source_at_tag", _no_worktree)
    monkeypatch.setattr(up, "upgrade_one", lambda *_a, **_kw: pytest.fail("adopted unclaimed"))
    lost = up.job_claims.Attempt(up.job_claims.LOST, holder="pc-a")
    monkeypatch.setattr(up.job_claims, "claim", lambda *_a, **_kw: lost)
    (tmp_path / "carameli").mkdir()
    (tmp_path / "carameli" / "DEVKIT_VERSION").write_text("v0.5.2\n", encoding="utf-8")
    ws = checkouts_root(tmp_path, "carameli")
    assert up.main(["--all", "--yes", "--root", str(ws), "--devkit", str(tmp_path)]) == 0
    assert "pc-a is already adopting devkit v0.5.3" in capsys.readouterr().out


def test_push_adoption_is_silent_once_the_branch_is_pushed(tmp_path, monkeypatch):
    """None hands `upgrade_one` on to the PR; GitHub is not asked about a push that went."""
    asked: list = []
    monkeypatch.setattr(up, "open_adoption_pr", lambda *a: asked.append(a) or "")
    pushed = up.push_adoption("data-lake", tmp_path, "v0.8.0", RecordingGit(), "b")
    assert pushed is None
    assert asked == []


def test_failed_outcome_drops_blank_lines_and_says_it_on_stderr(capsys):
    outcome = up.failed_outcome("x", 2, "first  ", "", "  \n", "second")
    assert outcome == up.Outcome("x", 2, "first\nsecond")
    assert capsys.readouterr().err == "first\nsecond\n"


def test_a_refused_push_with_no_adoption_pr_open_still_fails(tmp_path, monkeypatch):
    """The other half: an open PR for an *older* release is no excuse, and with none at
    all the refusal is the failure it always was, git's words last."""
    run = BoxRun(tmp_path, monkeypatch)
    monkeypatch.setattr(up.sweep, "git_for", lambda _p: refusing_git([]))
    older = {"number": 7, "headRefName": f"{up.upgrade_branch_stem('v0.7.0')}1130", "url": "u/7"}
    monkeypatch.setattr(up.sweep, "gh_for", lambda _p: gh_listing([older]))
    outcome = run.run(tmp_path)
    assert outcome.code == 2
    assert "FAILED at `git push`" in outcome.detail
    assert outcome.detail.rstrip().endswith("error: failed to push some refs to 'origin'")
    assert run.pr_plans == []


# --- the failure artifact ----------------------------------------------------


def test_a_clean_run_writes_an_empty_artifact():
    """Empty rather than absent: a stale report is how the next reader gets sent after
    a failure that was fixed two runs ago."""
    assert up.artifact_body("v0.7.0", False, [up.Outcome("carameli", 0)]) == ""
    assert up.artifact_body("v0.7.0", False, []) == ""


def test_a_clean_run_says_so_on_stdout(tmp_path, monkeypatch, capsys):
    """The other half of "empty rather than absent", and the half that was missing: an
    empty artifact and a silent run are the same evidence, so a successful pass left
    nothing that distinguished it from one that died before writing anything. Asked
    whether an upgrade had worked, the only honest reading of what it left was "cannot
    tell". The line names the release, because that is the fact a reader wants."""
    monkeypatch.setattr(up, "REPO_ROOT", tmp_path)
    assert up._finish("v0.7.0", False, [up.Outcome("carameli", 0)]) == 0
    out = capsys.readouterr().out
    assert "v0.7.0" in out
    assert up.ARTIFACT.as_posix() in out
    assert (tmp_path / up.ARTIFACT).read_text(encoding="utf-8") == ""


def test_a_failing_run_never_claims_to_be_clean(tmp_path, monkeypatch, capsys):
    """The reversion check for the line above: it is keyed on the artifact being empty,
    which is the same predicate that decides whether anything needs a human. A run with a
    refusal in it gets the pointer on stderr and no reassurance on stdout."""
    monkeypatch.setattr(up, "REPO_ROOT", tmp_path)
    assert up._finish("v0.7.0", False, [up.Outcome("carameli", 2, "FAILED at `git commit`")]) == 2
    captured = capsys.readouterr()
    assert "clean" not in captured.out
    assert up.ARTIFACT.as_posix() in captured.err


def test_the_artifact_carries_each_failure_and_the_command_that_retries_it():
    body = up.artifact_body(
        "v0.7.0",
        False,
        [
            up.Outcome("carameli", 2, "upgrade: carameli -- FAILED at `git commit`"),
            up.Outcome("apt-finder", 1, "upgrade: apt-finder -- 3 uncommitted file(s)"),
            up.Outcome("ibkr_trader", 0),
        ],
    )
    assert "=== carameli (exit 2) ===" in body
    assert "FAILED at `git commit`" in body
    assert "3 uncommitted file(s)" in body
    assert "upgrade-project.py carameli,apt-finder --yes" in body
    assert "ibkr_trader" not in body


def test_the_artifact_says_which_mode_produced_it():
    """A refusal from a dry run and one from an apply need different next steps."""
    refused = [up.Outcome("carameli", 1, "parked on a task branch")]
    assert "(dry run)" in up.artifact_body("v0.7.0", True, refused)
    assert "(apply)" in up.artifact_body("v0.7.0", False, refused)


def test_a_run_that_never_reached_a_project_still_writes_one(tmp_path, monkeypatch, capsys):
    """A name the registry lacks and `devkit has no tags` are the failures most likely
    to be read hours later out of a task terminal nobody was watching."""
    assert up.main(["nope", "--root", str(tmp_path / "missing")]) == 2
    written = (up.REPO_ROOT / up.ARTIFACT).read_text(encoding="utf-8")
    assert "nope not in the project registry" in written
    assert up.ARTIFACT.as_posix() in capsys.readouterr().err


def test_the_retired_workspace_flag_is_a_usage_error(tmp_path, monkeypatch):
    """`--workspace` named the root by a retired VS Code file; `--root` replaced it."""
    refuses_retired_flag(
        monkeypatch, up.main, ["nope", "--workspace", str(tmp_path / "w")], "--workspace"
    )


def test_a_run_with_nothing_to_do_clears_what_the_last_one_left(tmp_path, monkeypatch):
    """The scheduled-run case: proving the workspace is current must also retract the
    previous run's report, or the artifact outlives the problem it describes."""
    stale = up.write_artifact(up.REPO_ROOT, "=== carameli (exit 2) ===\nold news\n")
    monkeypatch.setattr(up, "latest_tag", lambda _devkit: "v0.5.3")
    monkeypatch.setattr(up, "commit_for", lambda _devkit, _rev: RELEASE_COMMIT)
    stamps_on_main(monkeypatch)
    (tmp_path / "carameli").mkdir()
    (tmp_path / "carameli" / "DEVKIT_VERSION").write_text("9d95e44\n", encoding="utf-8")
    ws = checkouts_root(tmp_path, "carameli")
    assert up.main(["--all", "--yes", "--root", str(ws), "--devkit", str(tmp_path)]) == 0
    assert stale.read_text(encoding="utf-8") == ""


def test_an_unwritable_logs_directory_does_not_fail_the_upgrade(tmp_path):
    """The artifact is a report about the work, never a precondition for it."""
    blocked = tmp_path / "wall"
    blocked.write_text("not a directory", encoding="utf-8")
    assert up.write_artifact(blocked, "anything") is None


# --- what the tag does not carry ---


def diffs(names: list[str], code: int = 0, default: str = "master"):
    """A git whose `diff --name-only <tag>..origin/<default>` serves `names`."""

    def git(*args: str):
        if args[:2] == ("diff", "--name-only"):
            return subprocess.CompletedProcess(["git", *args], code, "\n".join(names), "")
        if args[:2] == ("symbolic-ref", "refs/remotes/origin/HEAD"):
            return subprocess.CompletedProcess(["git", *args], 0, f"origin/{default}", "")
        return subprocess.CompletedProcess(["git", *args], 0, "", "")

    return git


def lag(monkeypatch, changed: list[str], vendored: list[str], code: int = 0):
    monkeypatch.setattr(up.sweep, "git_for", lambda _p: diffs(changed, code))
    monkeypatch.setattr(up.tb, "detect_default_branch", lambda *_a, **_kw: "master")
    monkeypatch.setattr(up, "manifest_paths", lambda: vendored)
    return up.unreleased_vendored_changes(Path("devkit"), "v0.5.3")


def test_a_vendored_fix_that_is_not_tagged_yet_is_reported(tmp_path, monkeypatch):
    """The whole delivery gap: this script pulls from a worktree at the newest tag, so
    a MANIFEST change merged after it reaches nobody, and both ends stay green."""
    found = lag(
        monkeypatch,
        ["scripts/hooks/enforce-capped-bash.py", "README.md"],
        ["scripts/hooks/enforce-capped-bash.py"],
    )
    assert found == ["scripts/hooks/enforce-capped-bash.py"]


def test_a_change_outside_the_manifest_is_not_a_delivery_gap(tmp_path, monkeypatch):
    """devkit's own generator and workspace tooling are never vendored, so main moving
    ahead of the tag there costs a consumer nothing. Warning about it would fire on
    every run and teach the reader to skip the line that matters."""
    assert (
        lag(monkeypatch, ["scripts/new-project.py", "tests/test_sweep.py"], ["MANIFEST.md"]) == []
    )


def test_a_git_that_cannot_answer_is_not_a_gap(tmp_path, monkeypatch):
    """Best-effort: a diagnostic must never fail the upgrade it annotates."""
    assert lag(monkeypatch, ["scripts/hooks/hook.py"], ["scripts/hooks/hook.py"], code=128) == []


def test_the_warning_names_the_files_rather_than_counting_them():
    """A count cannot answer the reader's only question -- whether the fix they came
    for is in it."""
    line = up.unreleased_line(["scripts/hooks/enforce-capped-bash.py"], "v0.5.3")
    assert "scripts/hooks/enforce-capped-bash.py" in line
    assert "v0.5.3" in line


def test_the_warning_names_a_remedy_that_can_be_run():
    """It used to end "Cut a release first (RELEASING.md)" -- a pointer to a five-step
    checklist, i.e. a session's work, quoted at someone who was only running an upgrade.
    The remedy is one task now, so the line names the task and the command behind it."""
    line = up.unreleased_line(["scripts/hooks/lint-fix.py"], "v0.5.3")
    assert up.RELEASE_TASK in line
    assert up.RELEASE_COMMAND in line


def test_no_gap_says_nothing():
    assert up.unreleased_line([], "v0.5.3") == ""


def test_the_gap_is_reported_once_for_the_run_before_any_box(tmp_path, capsys, monkeypatch):
    """Once, and early: the answer is the same for every project, and a reader who came
    for a specific vendored fix needs it before four green adoption lines."""
    monkeypatch.setattr(up, "latest_tag", lambda _devkit: "v0.5.3")
    monkeypatch.setattr(up, "commit_for", lambda _devkit, _rev: RELEASE_COMMIT)
    monkeypatch.setattr(
        up, "unreleased_vendored_changes", lambda *_a: ["scripts/hooks/enforce-capped-bash.py"]
    )
    stamps_on_main(monkeypatch)
    for name in ("carameli", "ibkr_trader"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "DEVKIT_VERSION").write_text("9d95e44\n", encoding="utf-8")
    ws = checkouts_root(tmp_path, "carameli", "ibkr_trader")
    assert up.main(["--all", "--yes", "--root", str(ws), "--devkit", str(tmp_path)]) == 0
    assert capsys.readouterr().err.count("enforce-capped-bash.py") == 1


def _owed_release_run(tmp_path, monkeypatch, *selection: str) -> int:
    monkeypatch.setattr(up, "latest_tag", lambda _devkit: "v0.5.3")
    monkeypatch.setattr(up, "commit_for", lambda _devkit, _rev: RELEASE_COMMIT)
    monkeypatch.setattr(up, "unreleased_vendored_changes", lambda *_a: ["scripts/hooks/hook.py"])
    stamps_on_main(monkeypatch)
    (tmp_path / "carameli").mkdir()
    (tmp_path / "carameli" / "DEVKIT_VERSION").write_text("9d95e44\n", encoding="utf-8")
    ws = checkouts_root(tmp_path, "carameli")
    return up.main([*selection, "--yes", "--root", str(ws), "--devkit", str(tmp_path)])


def test_the_undelivered_release_reaches_the_artifact_and_a_named_runs_exit_code(
    tmp_path, capsys, monkeypatch
):
    """The gap this script exists to report was the one thing it reported *only* to
    stderr -- and the nightly pass runs under `pythonw`, whose stderr goes nowhere. So
    the machine's entire record of "every consumer is about to adopt a release missing
    the fix you merged" was an exit code of 0 beside a log saying the run was clean.

    Reverting either half fails here: drop the outcome and the artifact is empty, drop
    the exit code and the person who named a checkout is not told to cut a release."""
    assert _owed_release_run(tmp_path, monkeypatch, "carameli") == 1
    written = (up.REPO_ROOT / up.ARTIFACT).read_text(encoding="utf-8")
    assert "scripts/hooks/hook.py" in written
    assert up.RELEASE_TASK in written


def test_the_unattended_pass_records_the_owed_release_but_does_not_fail_on_it(
    tmp_path, capsys, monkeypatch
):
    """The regression (ledger 619cf2dd): the 03:00 `--all` run exited 1 on the owed
    release ninety seconds before the fix pass, which cuts it, opened the release PR --
    and the ledger sent a fixer at a release already cut. The artifact keeps the line."""
    assert _owed_release_run(tmp_path, monkeypatch, "--all") == 0
    written = (up.REPO_ROOT / up.ARTIFACT).read_text(encoding="utf-8")
    assert "scripts/hooks/hook.py" in written
    assert up.owes_only_a_release(written)


def test_the_run_code_spares_only_the_owed_release_and_only_unattended():
    owed = up.Outcome(up.RELEASE_SCOPED, 1, "cut a release")
    assert up.run_code([owed], unattended=True) == 0
    assert up.run_code([owed], unattended=False) == 1
    assert up.run_code([owed, up.Outcome("carameli", 2, "x")], unattended=True) == 2
    assert up.run_code([up.Outcome(up.RUN_SCOPED, 2, "x")], unattended=True) == 2
    assert up.run_code([], unattended=True) == 0


def test_a_run_level_outcome_is_not_offered_as_a_retry_target():
    """`(run)` and `(release)` belong to no checkout, and the header used to feed them
    to the retry line anyway -- handing whoever found the artifact
    `upgrade-project.py (run) --yes`, a command that exits 2 on its own argument,
    offered as the way out of a failure."""
    only_run_scoped = up.artifact_body(
        "v0.7.0", False, [up.Outcome(up.RUN_SCOPED, 2, "upgrade: no workspace file at X")]
    )
    assert "no workspace file" in only_run_scoped
    assert "# retry:" not in only_run_scoped

    mixed = up.artifact_body(
        "v0.7.0",
        False,
        [
            up.Outcome(up.RELEASE_SCOPED, 1, "cut a release"),
            up.Outcome("carameli", 2, "FAILED at `git commit`"),
        ],
    )
    assert "# retry: python scripts/upgrade-project.py carameli --yes" in mixed
    assert up.RELEASE_SCOPED not in mixed.split("# unresolved:")[0]


def test_the_unresolved_header_is_read_back_name_by_name():
    body = up.artifact_body(
        "v0.7.0",
        False,
        [up.Outcome(up.RELEASE_SCOPED, 1, "cut a release"), up.Outcome("carameli", 2, "x")],
    )
    assert up.unresolved_names(body) == [up.RELEASE_SCOPED, "carameli"]
    assert up.unresolved_names("") == []


def test_only_an_artifact_holding_nothing_but_the_owed_release_owes_only_a_release():
    owed = up.Outcome(up.RELEASE_SCOPED, 1, "cut a release")
    assert up.owes_only_a_release(up.artifact_body("v0.7.0", False, [owed]))
    assert not up.owes_only_a_release(
        up.artifact_body("v0.7.0", False, [owed, up.Outcome("carameli", 1, "x")])
    )
    assert not up.owes_only_a_release(
        up.artifact_body("v0.7.0", False, [up.Outcome(up.RUN_SCOPED, 1, "x")])
    )
    assert not up.owes_only_a_release("")
