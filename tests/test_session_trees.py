"""Tests for `scripts/session_trees.py` -- reaping a merged `.claude/worktrees` tree.

The ledger report this answers: a fixer tree's compose project (`carameli-fix-nightly-
0919`, 1.3 GB) outlived its merged PR by days, because `worktree.py reconcile` reaps only
the box tier and nothing else ever removed a session tree. Every test here pins a way a
tree could hold the only copy of something, and so must be kept.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import subprocess
from pathlib import Path, PurePosixPath

import fix_stranded
import pytest
from support import load_script

st = load_script("scripts/session_trees.py")

QUIET = st.QUIET_HOURS * 3600 + 1
NOW = _dt.datetime(2026, 11, 5, tzinfo=_dt.UTC)


@pytest.fixture(autouse=True)
def no_live_sessions(monkeypatch):
    """No test here asks this machine's `claude agents`: none is in any tree."""
    monkeypatch.setattr(st, "agent_sessions", lambda: [])


def done(code: int = 0, out: str = "", err: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], code, out, err)


def porcelain(*trees: tuple[str, str, str, bool]) -> str:
    blocks = []
    for path, branch, head, locked in trees:
        lines = [f"worktree {path}", f"HEAD {head}", f"branch refs/heads/{branch}"]
        blocks.append("\n".join([*lines, *(["locked"] if locked else [])]))
    return "\n\n".join(blocks) + "\n"


def tree(tmp_path: Path, name: str = "fix-nightly-0919", **kw):
    path = tmp_path / "carameli" / ".claude" / "worktrees" / name
    return st.Tree(
        path=path,
        branch=kw.get("branch", f"agent/{name}"),
        head=kw.get("head", "abc"),
        locked=kw.get("locked", False),
    )


def judge(one, checkout: Path, dirty, merged: dict, idle, **kw) -> str:
    """`st.verdict` with what the pass read of the tree spelled out; `stillborn` and
    `abandoned` by keyword, as the pass hands them."""
    seen = st.Seen(dirty, idle, kw.get("stillborn", False))
    return st.verdict(one, checkout, seen, merged, kw.get("abandoned"))


# --- reading git and gh -------------------------------------------------------------


def test_the_porcelain_is_read_with_branch_head_and_lock():
    text = porcelain(("C:/w/carameli", "master", "111", False), ("C:/w/t", "agent/x", "222", True))
    found = st.parse_trees(text)
    assert [(t.path.name, t.branch, t.head, t.locked) for t in found] == [
        ("carameli", "master", "111", False),
        ("t", "agent/x", "222", True),
    ]
    assert st.parse_trees("worktree C:/w/d\nHEAD 333\ndetached\n")[0].branch == ""


def test_merged_heads_keeps_only_well_formed_rows():
    payload = json.dumps([{"headRefName": "a", "headRefOid": "1"}, {"headRefName": "b"}, "x"])
    assert st.merged_heads(payload) == {"a": "1"}
    assert st.merged_heads("not json") == {}


def test_a_branch_that_merged_twice_is_named_by_its_newer_pr():
    """`gh` lists newest first. #1143 then #1144 merged from one branch, and the tree at
    #1144's head stood for six days because #1143's was the one compared."""
    newest_first = [{"headRefName": "a", "headRefOid": oid} for oid in ("1144", "1143")]
    assert st.merged_heads(json.dumps(newest_first)) == {"a": "1144"}


def pulls(*merged_at: str | None, code: int = 0):
    """`gh` answering `commits/<sha>/pulls` with one PR for each `merged_at`."""
    asked: list[tuple] = []

    def gh(*args):
        asked.append(args)
        if args[0] != "api":
            return done(out="[]")
        return done(code, out=json.dumps([{"merged_at": at} for at in merged_at]))

    return gh, asked


def test_a_commit_landed_only_when_a_pr_that_holds_it_merged(tmp_path):
    one = tree(tmp_path, head="f00d")
    gh, asked = pulls(None, "2026-12-24T07:18:43Z")
    assert st.pr_holding(one, gh) == st.MERGED, "closed as #1248, merged as #1249"
    assert asked == [("api", "repos/{owner}/{repo}/commits/f00d/pulls")]
    assert st.pr_holding(one, pulls(None)[0]) == st.NO_PR, "closed unmerged"
    assert st.pr_holding(one, pulls()[0]) == st.NO_PR
    is_open = json.dumps([{"merged_at": None, "state": "open"}])
    assert st.pr_holding(one, lambda *args: done(out=is_open)) == st.OPEN


def test_a_commit_github_never_had_is_an_answer_and_an_outage_is_not(tmp_path):
    one = tree(tmp_path)
    never = "gh: No commit found for SHA: abc (HTTP 422)"
    assert st.pr_holding(one, lambda *args: done(1, err=never)) == st.NO_PR
    assert st.pr_holding(one, pulls("2026-12-24", code=1)[0]) == st.UNASKED, "gh failed"
    assert st.pr_holding(one, lambda *args: done(out="not json")) == st.UNASKED
    assert st.pr_holding(one, lambda *args: done(out='{"message": "x"}')) == st.UNASKED


def test_the_compose_name_is_the_trees_own(tmp_path):
    assert st.compose_name(tmp_path) == ""
    (tmp_path / ".env").write_text('X=1\nCOMPOSE_PROJECT_NAME="carameli-fix-0919"\n', "utf-8")
    assert st.compose_name(tmp_path) == "carameli-fix-0919"


def test_generated_files_and_line_ending_churn_are_noise_not_work(tmp_path):
    def run(argv):
        if "status" in argv:
            return done(out="?? AGENTS.md\n M .secrets.baseline\n M app.py\n?? notes.txt\n")
        return done(0 if argv[-1] == ".secrets.baseline" else 1)  # `diff --quiet`

    work, noise = st.changes(tmp_path, run)
    assert work == ["app.py", "notes.txt"]
    assert noise == ["AGENTS.md", ".secrets.baseline"]
    assert st.changes(tmp_path, lambda argv: done(128)) is None


# --- the verdict --------------------------------------------------------------------


def test_a_clean_quiet_tree_whose_pr_merged_at_its_head_is_reaped(tmp_path):
    one = tree(tmp_path)
    assert judge(one, tmp_path / "carameli", False, {one.branch: "abc"}, QUIET) == ""


def stamped(tmp_path: Path, dead: str, sent: str = "2026-11-01T00:00:00+00:00", **kw):
    """A tree carrying the stamp the pass leaves on a session it judged dead."""
    one = tree(tmp_path, **kw)
    (one.path / "logs").mkdir(parents=True, exist_ok=True)
    (one.path / "logs" / "fix-dispatch.json").write_text(
        json.dumps({"agent": "claude-bg", "dead": dead, "when": sent}), encoding="utf-8"
    )
    return one


def on_origin(argv):
    """git answering that every commit of the HEAD asked about is on a remote."""
    return done(out="0\n" if "rev-list" in argv else "")


def test_a_session_that_never_got_a_word_in_left_nothing_to_keep(tmp_path):
    """94 of photolab's 96 trees: one a half hour for three days, each cut for a session
    its launcher refused or never started, then kept for good, because no merged PR will
    ever name them. Over the machine that was 150 of 272 trees, and every delete dropdown
    and every reap pass read each one; worktreeRow went past its budget on them."""
    assert len(st.STILLBORN) == 4, "a hook refusing the prompt leaves nothing either"
    for dead in st.STILLBORN:
        assert st.stillborn(stamped(tmp_path, dead), on_origin, NOW)


def test_only_a_stale_stamp_on_a_session_that_never_spoke_is_stillborn(tmp_path):
    no_stamp = tree(tmp_path, name="no-stamp")
    assert not st.stillborn(no_stamp, on_origin, NOW), "a person's tree carries none"
    spoke = stamped(tmp_path, st.fix_reports.NO_OUTCOME, name="spoke")
    assert not st.stillborn(spoke, on_origin, NOW), "a session that worked may have left work"
    alive = tree(tmp_path, name="alive")
    (alive.path / "logs").mkdir(parents=True)
    (alive.path / "logs" / "fix-dispatch.json").write_text("{}", encoding="utf-8")
    assert not st.stillborn(alive, on_origin, NOW), "not judged dead"
    untrusted = st.fix_reports.UNTRUSTED
    recent = stamped(tmp_path, untrusted, sent=NOW.isoformat(), name="recent")
    assert not st.stillborn(recent, on_origin, NOW), "the pass may send it again"
    odd = stamped(tmp_path, untrusted, sent="soon", name="odd")
    assert not st.stillborn(odd, on_origin, NOW), "an unreadable stamp keeps the tree"
    naive = stamped(tmp_path, untrusted, sent="2026-11-01T00:00:00", name="naive")
    assert not st.stillborn(naive, on_origin, NOW), "so does one with no offset"


def test_a_commit_only_this_tree_holds_keeps_it_whatever_the_stamp_says(tmp_path):
    """A resent session reuses a PR's tree, so the stamp alone does not prove it empty."""
    one = stamped(tmp_path, st.fix_reports.NEVER_STARTED)
    assert not st.stillborn(one, lambda argv: done(out="2\n"), NOW)
    assert not st.stillborn(one, lambda argv: done(128), NOW), "git could not say"


def test_a_stillborn_tree_needs_no_merged_pr_and_no_transcript(tmp_path):
    one = tree(tmp_path)
    checkout = tmp_path / "carameli"
    assert judge(one, checkout, False, {}, None, stillborn=True) == ""
    assert judge(one, checkout, False, {}, QUIET, stillborn=True) == ""
    assert "within" in judge(one, checkout, False, {}, 60, stillborn=True), "someone is in it"
    assert "uncommitted" in judge(one, checkout, True, {}, None, stillborn=True)
    assert judge(one, checkout, None, {}, None, stillborn=True), "status unreadable"
    locked = tree(tmp_path, locked=True)
    assert "locked" in judge(locked, checkout, False, {}, None, stillborn=True)


def test_seen_defaults_to_a_tree_that_started(tmp_path):
    """`Seen` without `stillborn` is an ordinary tree: an unknown `idle` keeps it."""
    one = tree(tmp_path)
    merged = {one.branch: "abc"}
    assert st.Seen(False, None).stillborn is False
    assert st.verdict(one, tmp_path / "carameli", st.Seen(False, None), merged)
    assert st.verdict(one, tmp_path / "carameli", st.Seen(False, QUIET), merged) == ""


def test_closed_heads_keeps_only_prs_closed_without_merging():
    payload = json.dumps(
        [
            {"headRefName": "a", "headRefOid": "1", "state": "CLOSED"},
            {"headRefName": "b", "headRefOid": "2", "state": "MERGED"},
            {"headRefName": "c", "state": "CLOSED"},
            "x",
        ]
    )
    assert st.closed_heads(payload) == {"a": "1"}
    assert st.closed_heads("not json") == {}


def test_only_a_tree_the_pass_stamped_is_dispatched(tmp_path):
    assert not st.dispatched(tree(tmp_path, name="mine"))
    assert st.dispatched(stamped(tmp_path, st.fix_reports.NO_OUTCOME, name="sent"))


def test_a_dispatched_tree_whose_pr_closed_at_its_head_may_go(tmp_path):
    one = tree(tmp_path)
    checkout = tmp_path / "carameli"
    assert judge(one, checkout, False, {}, QUIET, abandoned={one.branch: "abc"}) == ""
    kept = {
        "commits after the close": judge(
            one, checkout, False, {}, QUIET, abandoned={one.branch: "def"}
        ),
        "not dispatched": judge(one, checkout, False, {}, QUIET, abandoned=None),
        "dirty": judge(one, checkout, True, {}, QUIET, abandoned={one.branch: "abc"}),
        "recently used": judge(one, checkout, False, {}, 60, abandoned={one.branch: "abc"}),
    }
    assert all(kept.values()), [name for name, why in kept.items() if not why]


def _abandoned_checkout(tmp_path, closed_code: int = 0):
    checkout = tmp_path / "carameli"
    one = stamped(tmp_path, st.fix_reports.NO_OUTCOME)
    listing = porcelain(
        (str(checkout), "master", "000", False), (str(one.path), one.branch, one.head, False)
    )

    def run(argv):
        if argv[-2:] == ["list", "--porcelain"]:
            return done(out=listing)
        return done(out="1\n" if "rev-list" in argv else "")

    asked: list[tuple] = []

    def gh(*args):
        asked.append(args)
        if "closed" in args:
            row = {"headRefName": one.branch, "headRefOid": one.head, "state": "CLOSED"}
            return done(closed_code, out=json.dumps([row]))
        return done(out="[]")

    return checkout, run, (lambda path: gh), asked


def test_a_pass_reaps_a_fixer_tree_whose_pr_was_closed_and_says_why(tmp_path):
    checkout, run, gh, asked = _abandoned_checkout(tmp_path)
    said: list[str] = []
    assert st.sweep_checkout(checkout, True, said.append, run, gh, lambda p: QUIET) == 0
    assert said == [
        "session tree carameli:fix-nightly-0919: its PR closed unmerged at this HEAD -- reaped"
    ]
    assert any("closed" in args for args in asked)


def test_closed_prs_that_cannot_be_read_keep_the_tree_and_say_so(tmp_path):
    checkout, run, gh, _asked = _abandoned_checkout(tmp_path, closed_code=1)
    said: list[str] = []
    assert st.sweep_checkout(checkout, True, said.append, run, gh, lambda p: QUIET) == 0
    assert said == ["session trees in carameli: closed PRs could not be read -- those kept"]


def test_a_checkout_with_no_dispatched_tree_asks_for_no_closed_prs(tmp_path):
    checkout, run, gh, _calls = _checkout(tmp_path, head="newer")
    asked: list[tuple] = []

    def counting(path):
        inner = gh(path)
        return lambda *args: asked.append(args) or inner(*args)

    st.sweep_checkout(checkout, False, [].append, run, counting, lambda p: QUIET)
    assert not any("closed" in args for args in asked)


def _stillborn_checkout(tmp_path, count: int):
    """A checkout with `count` stillborn trees, and the `run` that stands for its git."""
    checkout = tmp_path / "carameli"
    trees = [stamped(tmp_path, st.fix_reports.UNTRUSTED, name=f"t{n}") for n in range(count)]
    listing = porcelain(
        (str(checkout), "master", "000", False),
        *((str(one.path), one.branch, one.head, False) for one in trees),
    )
    calls: list[list[str]] = []

    def run(argv):
        calls.append(argv)
        if argv[-2:] == ["list", "--porcelain"]:
            return done(out=listing)
        return on_origin(argv)

    return checkout, run, (lambda path: lambda *args: done(out="[]")), calls


def test_a_pass_reaps_a_stillborn_tree_and_says_why(tmp_path):
    checkout, run, gh, calls = _stillborn_checkout(tmp_path, 1)
    said: list[str] = []
    assert st.sweep_checkout(checkout, True, said.append, run, gh, lambda p: None) == 0
    assert said == ["session tree carameli:t0: its session never started at this HEAD -- reaped"]
    assert any(argv[-3:-1] == ["worktree", "remove"] for argv in calls)


def test_a_backlog_of_stillborn_trees_drains_over_passes(tmp_path):
    """Each removal deletes a whole tree, and the first pass after this shipped found 150.
    The scheduled job must still finish before its next fire."""
    extra = st.STILLBORN_PER_PASS + 3
    checkout, run, gh, _calls = _stillborn_checkout(tmp_path, extra)
    said: list[str] = []
    assert st.sweep_checkout(checkout, False, said.append, run, gh, lambda p: None) == 0
    assert len(said) == st.STILLBORN_PER_PASS


def test_every_reason_to_keep_a_tree_keeps_it(tmp_path):
    checkout = tmp_path / "carameli"
    one = tree(tmp_path)
    merged = {one.branch: "abc"}
    kept = {
        "the checkout itself": judge(
            st.Tree(checkout, "master", "abc", False), checkout, False, merged, QUIET
        ),
        "a box": judge(
            st.Tree(tmp_path / ".worktrees" / "carameli--x", one.branch, "abc", False),
            checkout,
            False,
            merged,
            QUIET,
        ),
        "locked": judge(tree(tmp_path, locked=True), checkout, False, merged, QUIET),
        "recently used": judge(one, checkout, False, merged, 60),
        "unknown activity": judge(one, checkout, False, merged, None),
        "unreadable status": judge(one, checkout, None, merged, QUIET),
        "dirty": judge(one, checkout, True, merged, QUIET),
        "detached": judge(tree(tmp_path, branch=""), checkout, False, merged, QUIET),
        "no merged PR": judge(one, checkout, False, {}, QUIET),
        "commits after the merge": judge(one, checkout, False, {one.branch: "def"}, QUIET),
    }
    assert all(kept.values()), [name for name, why in kept.items() if not why]


# --- acting -------------------------------------------------------------------------


def test_the_reap_downs_the_trees_own_stack_then_removes_it_without_force(tmp_path):
    one = tree(tmp_path)
    one.path.mkdir(parents=True)
    env = "COMPOSE_PROJECT_NAME=carameli-fix-nightly-0919\n"  # pragma: allowlist secret - a compose project name, not a credential
    (one.path / ".env").write_text(env, "utf-8")
    (one.path / "AGENTS.md").write_text("generated", "utf-8")
    calls: list[list[str]] = []
    error = st.reap(
        one, tmp_path / "carameli", lambda argv: calls.append(argv) or done(), ["AGENTS.md"]
    )
    assert error == ""
    assert not (one.path / "AGENTS.md").exists()
    assert calls[0] == ["docker", "compose", "-p", "carameli-fix-nightly-0919", "down", "-v"]
    assert calls[1][-3:] == ["worktree", "remove", str(one.path)]
    assert "--force" not in calls[1]


def test_a_compose_name_equal_to_the_checkouts_is_never_downed(tmp_path):
    """That name is the static checkout's stack -- its volumes hold the dev database."""
    one = tree(tmp_path)
    one.path.mkdir(parents=True)
    (one.path / ".env").write_text("COMPOSE_PROJECT_NAME=carameli\n", "utf-8")
    calls: list[list[str]] = []
    st.reap(one, tmp_path / "carameli", lambda argv: calls.append(argv) or done())
    assert not any(argv[0] == "docker" for argv in calls)


def test_a_refused_removal_is_reported_with_gits_words(tmp_path):
    one = tree(tmp_path)
    error = st.reap(one, tmp_path / "carameli", lambda argv: done(1, err="contains modified"))
    assert "refused" in error and "contains modified" in error


def _remover(error: str = ""):
    removed: list[Path] = []

    def remove(path: Path) -> tuple[str, list[str]]:
        removed.append(path)
        return error, []

    return removed, remove


def test_a_removal_the_filesystem_refused_partway_is_finished(tmp_path):
    """devkit, 2026-09-29: git dropped the `.git` link and the registration, then a
    `.venv` file failed with `Invalid argument` -- a husk no later pass would name."""
    one = tree(tmp_path)
    (one.path / ".venv").mkdir(parents=True)
    calls: list[list[str]] = []
    said = "error: failed to delete 'C:/x/fix-0928': Invalid argument"
    removed, remove = _remover()

    def run(argv):
        calls.append(argv)
        return done(255, err=said) if "remove" in argv else done()

    assert st.reap(one, tmp_path / "carameli", run, remove=remove) == ""
    assert removed == [one.path]
    assert calls[-1][-2:] == ["worktree", "prune"]


def test_a_tree_gone_after_a_filesystem_refusal_is_reaped(tmp_path):
    """ad9e1a06: git's delete was refused (`Permission denied`) on a directory it had
    already marked for deletion, and the directory went when the last handle closed.
    Nothing is left to finish, so the registration is pruned and the reap succeeded --
    it is not "git worktree remove refused"."""
    one = tree(tmp_path)  # never created: gone by the time git's refusal returns
    calls: list[list[str]] = []
    said = "error: failed to delete 'C:/x/fix-1007-4': Permission denied"
    removed, remove = _remover("should not be asked")

    def run(argv):
        calls.append(argv)
        return done(255, err=said) if "remove" in argv else done()

    assert st.reap(one, tmp_path / "carameli", run, remove=remove) == ""
    assert removed == []
    assert calls[-1][-2:] == ["worktree", "prune"]


def test_a_finish_that_fails_too_names_both_failures(tmp_path):
    one = tree(tmp_path)
    one.path.mkdir(parents=True)
    _removed, remove = _remover("x.pyd: Access is denied")
    run = lambda argv: done(255, err="Invalid argument") if "remove" in argv else done()
    error = st.reap(one, tmp_path / "carameli", run, remove=remove)
    assert "Invalid argument" in error and "x.pyd: Access is denied" in error


def test_a_dirty_tree_refusal_is_never_finished_by_hand(tmp_path):
    one = tree(tmp_path)
    one.path.mkdir(parents=True)
    (one.path / ".git").write_text("gitdir: elsewhere", "utf-8")
    removed, remove = _remover()
    run = lambda argv: done(128, err="contains modified or untracked files, use --force")
    error = st.reap(one, tmp_path / "carameli", run, remove=remove)
    assert "refused" in error and removed == []


def _husks(tmp_path):
    checkout = tmp_path / "carameli"
    root = checkout / ".claude" / "worktrees"
    (root / "husk-0928" / ".venv").mkdir(parents=True)
    (root / "busy-0929").mkdir()
    (root / "fix-nightly-0919").mkdir()  # registered: its own reap decides it
    (root / "hand-cut").mkdir()
    (root / "hand-cut" / ".git").write_text("gitdir: elsewhere", "utf-8")
    listed = [st.Tree(checkout, "master", "000", False), tree(tmp_path)]
    return checkout, root, listed


def test_a_husk_is_an_unregistered_tier_directory_with_no_git_link(tmp_path):
    checkout, root, listed = _husks(tmp_path)
    assert st.husks(checkout, listed) == [root / "busy-0929", root / "husk-0928"]
    assert st.husks(tmp_path / "no-tier-here", []) == []


def test_sweep_husks_removes_a_quiet_husk_and_keeps_a_busy_one(tmp_path):
    checkout, root, listed = _husks(tmp_path)
    idle = lambda path: 60 if path.name == "busy-0929" else QUIET
    said: list[str] = []
    removed, remove = _remover()
    assert st.sweep_husks(checkout, listed, False, said.append, idle, remove) == 0
    assert said == ["session tree carameli:husk-0928: a husk a removal left behind -- would remove"]
    assert removed == []
    said.clear()
    assert st.sweep_husks(checkout, listed, True, said.append, idle, remove) == 0
    assert removed == [root / "husk-0928"]
    assert said == ["session tree carameli:husk-0928: a husk a removal left behind -- removed"]
    _removed, refused = _remover("Access is denied")
    said.clear()
    assert st.sweep_husks(checkout, listed, True, said.append, lambda p: None, refused) == 0
    assert st.sweep_husks(checkout, listed, True, said.append, idle, refused) == 1
    assert said == ["session tree carameli:husk-0928: could not remove its husk: Access is denied"]


def test_the_checkout_sweep_counts_husks_even_with_no_session_tree(tmp_path, monkeypatch):
    checkout = tmp_path / "carameli"
    (checkout / ".claude" / "worktrees" / "husk").mkdir(parents=True)
    monkeypatch.setattr(st.box_teardown, "force_remove_box", lambda path: ("denied", []))
    run = lambda argv: done(out=porcelain((str(checkout), "master", "000", False)))
    said: list[str] = []
    gh = lambda path: lambda *args: done(1)
    assert st.sweep_checkout(checkout, True, said.append, run, gh, lambda p: QUIET) == 1
    assert said == ["session tree carameli:husk: could not remove its husk: denied"]


def _admin_only(monkeypatch, elevated: bool = False) -> None:
    """The carameli husk of 2026-09-29: a `.pytest_cache` only Administrators may open."""
    monkeypatch.setattr(st.wt_profile, "is_elevated", lambda: elevated)
    monkeypatch.setattr(st.box_teardown, "unopenable", lambda path: [str(path / ".pytest_cache")])
    monkeypatch.setattr(
        st.box_teardown, "force_remove_box", lambda path: (".pytest_cache: Access is denied", [])
    )


def test_admin_only_answers_only_an_unelevated_pass_over_an_unopenable_entry(tmp_path, monkeypatch):
    husk = tmp_path / "husk"
    husk.mkdir()
    _admin_only(monkeypatch)
    assert st.admin_only(tmp_path / "gone") == ""
    why = st.admin_only(husk)
    assert why.startswith("only an administrator can remove it") and str(husk) in why
    monkeypatch.setattr(st.box_teardown, "unopenable", lambda path: ["a", "b", "c"])
    assert "left a (+2 more)" in st.admin_only(husk)
    monkeypatch.setattr(st.box_teardown, "unopenable", lambda path: [])
    assert st.admin_only(husk) == ""
    _admin_only(monkeypatch, elevated=True)
    assert st.admin_only(husk) == ""


def test_a_husk_only_an_administrator_can_delete_is_named_not_failed(tmp_path, monkeypatch):
    """carameli, 2026-09-29: an elevated session's pytest left a `.pytest_cache` whose ACL
    grants Administrators alone. The unelevated reap failed on it every run, so the ledger
    sent a fixer after it every run, and no fixer -- unelevated by design -- could act.
    The line now names the one command that clears it and who must run it."""
    checkout = tmp_path / "carameli"
    husk = checkout / ".claude" / "worktrees" / "declarative-finding-sky"
    husk.mkdir(parents=True)
    _admin_only(monkeypatch)
    run = lambda argv: done(out=porcelain((str(checkout), "master", "000", False)))
    said: list[str] = []
    gh = lambda path: lambda *args: done(1)
    assert st.sweep_checkout(checkout, True, said.append, run, gh, lambda p: QUIET) == 0
    assert len(said) == 1
    assert "only an administrator can remove it" in said[0]
    assert "elevated shell" in said[0] and str(husk) in said[0]
    assert str(husk / ".pytest_cache") in said[0]


def test_an_elevated_pass_that_still_fails_is_a_failure(tmp_path, monkeypatch):
    checkout = tmp_path / "carameli"
    (checkout / ".claude" / "worktrees" / "husk").mkdir(parents=True)
    _admin_only(monkeypatch, elevated=True)
    run = lambda argv: done(out=porcelain((str(checkout), "master", "000", False)))
    said: list[str] = []
    gh = lambda path: lambda *args: done(1)
    assert st.sweep_checkout(checkout, True, said.append, run, gh, lambda p: QUIET) == 1
    assert "could not remove its husk" in said[0]


def test_a_reap_only_an_administrator_can_finish_is_named_not_failed(tmp_path, monkeypatch):
    checkout, _run, gh, _calls = _checkout(tmp_path)
    one = tree(tmp_path)
    one.path.mkdir(parents=True)

    def run(argv):
        if argv[-2:] == ["list", "--porcelain"]:
            return _run(argv)
        return done(255, err="Access is denied") if "remove" in argv else done()

    _admin_only(monkeypatch)
    said: list[str] = []
    assert st.sweep_checkout(checkout, True, said.append, run, gh, lambda p: QUIET) == 0
    assert len(said) == 1 and "only an administrator can remove it" in said[0]


# What `compose down` said on every tree with a stack while Docker Desktop was stopped
# (3dfd297d, reap-stale at 2026-10-01 18:30).
ENGINE_STOPPED = (
    "failed to connect to the docker API at npipe:////./pipe/dockerDesktopLinuxEngine; "
    "check if the path is correct and if the daemon is running: "
    "open //./pipe/dockerDesktopLinuxEngine: The system cannot find the file specified."
)


def _stacked_checkout(
    tmp_path,
    down: subprocess.CompletedProcess[str],
    probe: subprocess.CompletedProcess[str] | None = None,
):
    """A merged tree with a stack of its own, whose `compose down` answers `down` and
    whose engine answers `st.ENGINE_PROBE` with `probe` -- by default, it answers."""
    checkout, listed, gh, calls = _checkout(tmp_path)
    one = tree(tmp_path)
    one.path.mkdir(parents=True)
    env = "COMPOSE_PROJECT_NAME=carameli-fix-pr-gate-0929\n"  # pragma: allowlist secret - a compose project name, not a credential
    (one.path / ".env").write_text(env, "utf-8")

    def run(argv):
        if argv == st.ENGINE_PROBE:
            return probe or done()
        return down if argv[0] == "docker" else listed(argv)

    return checkout, one, run, gh, calls


def test_a_stopped_docker_engine_keeps_the_tree_and_is_not_a_failure(tmp_path):
    """Reaping anyway would strand the stack's volumes with nothing left to name them,
    and failing sent a fixer after every run of the scheduled reap that nobody but
    Docker Desktop could act on."""
    checkout, one, run, gh, calls = _stacked_checkout(tmp_path, done(1, err=ENGINE_STOPPED))
    said: list[str] = []
    assert st.sweep_checkout(checkout, True, said.append, run, gh, lambda p: QUIET) == 0
    assert said == [f"session tree carameli:fix-nightly-0919: {st.ENGINE_DOWN}"]
    assert one.path.is_dir()
    assert not any("remove" in argv for argv in calls)


def test_the_default_runner_ends_a_wedged_compose_at_its_bound(monkeypatch):
    """bd12e216: a `compose down` on a wedged engine outlived `subprocess.run`'s timeout
    in the compose plugin that held its pipes. `_run` ends the whole tree instead, and a
    timeout reads as the failure it is; a missing docker is one too, never a raise."""
    seen = []

    def wedged(argv, timeout, **kwargs):
        seen.append((argv, timeout))
        return subprocess.CompletedProcess(argv, st.sweep.TIMED_OUT, "", "timed out after 300s")

    monkeypatch.setattr(st.sweep, "run_bounded", wedged)
    result = st._run(("docker", "compose", "-p", "x", "down"))
    assert (result.returncode, result.stderr) == (1, "timed out after 300s")
    assert seen == [(["docker", "compose", "-p", "x", "down"], 300)]

    monkeypatch.setattr(st.sweep, "run_bounded", lambda *a, **k: done(0, out="ok"))
    assert st._run(("git", "status")).stdout == "ok"

    def missing(*_a, **_k):
        raise FileNotFoundError("docker")

    monkeypatch.setattr(st.sweep, "run_bounded", missing)
    assert st._run(("docker", "info")).returncode == 1


def test_any_other_compose_down_failure_is_still_a_failure(tmp_path):
    checkout, _one, run, gh, _calls = _stacked_checkout(
        tmp_path, done(1, err="Error response from daemon: volume is in use")
    )
    said: list[str] = []
    assert st.sweep_checkout(checkout, True, said.append, run, gh, lambda p: QUIET) == 1
    assert len(said) == 1 and "could not reap: compose down -p" in said[0]
    assert "volume is in use" in said[0]


# The tail of what `compose down` said at 2026-10-09 17:00 (41383e56), while collectors.py
# held a restart of a wedged engine for a live scrape: a 500 on the container listing,
# in no spelling `box_teardown.DAEMON_DOWN_SIGNS` names.
ENGINE_WEDGED = (
    "request returned 500 Internal Server Error for API route and version http://%2F%2F.%2F"
    "pipe%2FdockerDesktopLinuxEngine/v1.51/containers/json?all=1&filters=%7B%22label%22%3A"
    "%7B%22com.docker.compose.oneoff%3DFalse%22%3Atrue%2C%22com.docker.compose.project%3D"
    "carameli-fix-pr-gate-0929%22%3Atrue%7D%7D, check if the server supports the requested "
    "API version"
)


def test_an_engine_that_cannot_list_containers_keeps_the_tree_whatever_compose_said(tmp_path):
    """The engine is asked, not only read: a wedged one fails in spellings no list of
    signs keeps up with, and 41383e56 failed the scheduled reap on one of them."""
    checkout, one, run, gh, calls = _stacked_checkout(
        tmp_path, done(1, err=ENGINE_WEDGED), probe=done(1, err=ENGINE_WEDGED)
    )
    said: list[str] = []
    assert st.sweep_checkout(checkout, True, said.append, run, gh, lambda p: QUIET) == 0
    assert said == [f"session tree carameli:fix-nightly-0919: {st.ENGINE_DOWN}"]
    assert one.path.is_dir()
    assert not any("remove" in argv for argv in calls)


def test_an_engine_that_lists_containers_makes_the_same_words_a_failure(tmp_path):
    checkout, _one, run, gh, _calls = _stacked_checkout(tmp_path, done(1, err=ENGINE_WEDGED))
    said: list[str] = []
    assert st.sweep_checkout(checkout, True, said.append, run, gh, lambda p: QUIET) == 1
    assert "could not reap: compose down -p" in said[0]


def test_the_engine_is_asked_only_after_compose_down_failed_in_unknown_words(tmp_path):
    asked: list[list[str]] = []
    for name, down, expected in [
        ("downed", done(), ""),
        ("stopped", done(1, err=ENGINE_STOPPED), st.ENGINE_DOWN),
    ]:
        checkout, one, run, _gh, _calls = _stacked_checkout(tmp_path / name, down)
        assert st.down_stack(one, checkout, lambda a, run=run: asked.append(a) or run(a)) == (
            expected
        )
    assert asked and st.ENGINE_PROBE not in asked


def test_down_stack_answers_before_the_tree_is_touched(tmp_path):
    """A tree kept for a stopped engine is kept whole: its generated files too."""
    _checkout_path, one, run, _gh, _calls = _stacked_checkout(tmp_path, done(1, err=ENGINE_STOPPED))
    (one.path / "AGENTS.md").write_text("generated", "utf-8")
    assert st.down_stack(one, tmp_path / "carameli", run) == st.ENGINE_DOWN
    assert st.reap(one, tmp_path / "carameli", run, ["AGENTS.md"]) == st.ENGINE_DOWN
    assert (one.path / "AGENTS.md").exists()
    assert st.down_stack(one, tmp_path / "carameli", lambda argv: done()) == ""
    assert st.down_stack(tree(tmp_path, "no-stack"), tmp_path / "carameli", pytest_fail) == ""


def pytest_fail(*_args):
    raise AssertionError("must not run")


def test_reap_outcome_reads_each_answer_of_a_reap(tmp_path, monkeypatch):
    assert st.reap_outcome(tmp_path, "") == ("its PR merged at this HEAD -- reaped", False)
    assert st.reap_outcome(tmp_path, st.ENGINE_DOWN) == (st.ENGINE_DOWN, False)
    assert st.reap_outcome(tmp_path, "denied") == ("could not reap: denied", True)
    _admin_only(monkeypatch)
    line, failed = st.reap_outcome(tmp_path, "denied")
    assert line.startswith("only an administrator can remove it") and not failed


def _checkout(tmp_path, head: str = "abc"):
    checkout = tmp_path / "carameli"
    one = tree(tmp_path, head=head)
    listing = porcelain(
        (str(checkout), "master", "000", False), (str(one.path), one.branch, head, False)
    )
    calls: list[list[str]] = []

    def run(argv):
        calls.append(argv)
        if argv[-2:] == ["list", "--porcelain"]:
            return done(out=listing)
        return done()

    gh = lambda path: (
        lambda *args: done(out=json.dumps([{"headRefName": one.branch, "headRefOid": "abc"}]))
    )
    return checkout, run, gh, calls


def on_main(own: str = "0"):
    """git answering that origin's default is `origin/main` and `own` commits of the HEAD
    are not on it."""

    def run(argv):
        if "rev-parse" in argv:
            return done(out="origin/main\n")
        if "rev-list" in argv:
            return done(out=f"{own}\n")
        return done()

    return run


def test_a_tree_holds_nothing_only_when_every_commit_is_on_origins_default(tmp_path):
    one = tree(tmp_path)
    assert st.holds_nothing(one, on_main("0"))
    assert not st.holds_nothing(one, on_main("2")), "a commit only this tree has"
    assert not st.holds_nothing(one, lambda argv: done(128)), "git could not say"
    assert not st.holds_nothing(one, lambda argv: done(out="0\n")), "no origin/HEAD"


def test_an_empty_tree_needs_no_pr_but_must_be_quiet_and_clean(tmp_path):
    one = tree(tmp_path)
    checkout = tmp_path / "carameli"

    def judged(dirty, idle):
        return st.verdict(one, checkout, st.Seen(dirty, idle, empty=True), {})

    assert judged(False, QUIET) == ""
    assert "within" in judged(False, 60)
    assert judged(False, None), "an unread store keeps an empty tree, unlike a stillborn one"
    assert "uncommitted" in judged(True, QUIET)


def test_a_pass_reaps_a_session_tree_that_ended_with_nothing_to_ship(tmp_path):
    """The fleet auditor's trees: seven on desktop-900mt6f on 2026-12-20, each at origin's
    commit, no intent and no PR, kept for good because no merged PR would name them."""
    checkout = tmp_path / "carameli"
    one = tree(tmp_path, name="fleet-audit-2026-12-18")
    listing = porcelain(
        (str(checkout), "master", "000", False), (str(one.path), one.branch, one.head, False)
    )
    calls: list[list[str]] = []
    git = on_main("0")

    def run(argv):
        calls.append(argv)
        return done(out=listing) if argv[-2:] == ["list", "--porcelain"] else git(argv)

    said: list[str] = []
    gh = lambda path: lambda *args: done(out="[]")
    assert st.sweep_checkout(checkout, True, said.append, run, gh, lambda p: QUIET) == 0
    assert said == [
        "session tree carameli:fleet-audit-2026-12-18: it holds no commit of its own "
        "at this HEAD -- reaped"
    ]
    assert any(argv[-3:-1] == ["worktree", "remove"] for argv in calls)


def test_an_empty_tree_is_reaped_though_its_branch_once_merged_at_another_head(tmp_path):
    """Robo QA of #1192 on desktop-900mt6f, 2026-12-20: six trees whose session landed its
    PR, then moved `HEAD` back onto origin's commit, held nothing for 26 to 462 hours. The
    merged PR named the branch at an older head, and the empty path skipped any branch a
    merged PR names, so neither path would ever let them go."""
    checkout = tmp_path / "carameli"
    one = tree(tmp_path, name="fix-harness-ledger-1219-12", head="on-main")
    listing = porcelain(
        (str(checkout), "master", "000", False), (str(one.path), one.branch, one.head, False)
    )
    calls: list[list[str]] = []
    git = on_main("0")

    def run(argv):
        calls.append(argv)
        return done(out=listing) if argv[-2:] == ["list", "--porcelain"] else git(argv)

    merged = json.dumps([{"headRefName": one.branch, "headRefOid": "landed-earlier"}])
    gh = lambda path: lambda *args: done(out=merged)
    said: list[str] = []
    assert st.sweep_checkout(checkout, True, said.append, run, gh, lambda p: QUIET) == 0
    assert said == [
        "session tree carameli:fix-harness-ledger-1219-12: it holds no commit of its own "
        "at this HEAD -- reaped"
    ]
    assert any(argv[-3:-1] == ["worktree", "remove"] for argv in calls)


def test_a_tree_whose_commits_a_merged_pr_holds_is_reaped_whatever_its_head(tmp_path):
    """2026-12-25: 17 landed trees in five checkouts, up to twenty days old. Their PR had
    gained a commit on GitHub before it merged, so no listed head was the tree's."""
    checkout, run, _gh, calls = _checkout(tmp_path)
    gh, _asked = pulls("2026-12-19T10:42:41Z")
    said: list[str] = []
    assert st.sweep_checkout(checkout, True, said.append, run, lambda p: gh, lambda p: QUIET) == 0
    assert said == [
        "session tree carameli:fix-nightly-0919: a merged PR holds its commits "
        "at this HEAD -- reaped"
    ]
    assert any(argv[-3:-1] == ["worktree", "remove"] for argv in calls)


def test_github_is_asked_of_no_tree_something_else_keeps(tmp_path):
    checkout, run, _gh, calls = _checkout(tmp_path)
    gh, asked = pulls("2026-12-19T10:42:41Z")
    dirty = lambda argv: done(out="?? notes.txt\n") if "status" in argv else run(argv)
    for git, idle in ((run, 60), (dirty, QUIET)):
        idle_for = lambda path, seconds=idle: seconds
        assert st.sweep_checkout(checkout, True, pytest_fail, git, lambda p: gh, idle_for) == 0
    assert not any(args[0] == "api" for args in asked)
    assert not any("remove" in argv for argv in calls)


def _unlanded_sweep(tmp_path, gh, idle: float, own: str = "1"):
    """What one pass says of a clean tree with `own` commits off origin's default, and
    whether it removed the tree."""
    checkout, listed, _gh, calls = _checkout(tmp_path)
    git = on_main(own)

    def run(argv):
        found = listed(argv)
        return found if argv[-1] == "--porcelain" and "list" in argv else git(argv)

    said: list[str] = []
    assert st.sweep_checkout(checkout, True, said.append, run, lambda p: gh, lambda p: idle) == 0
    return said, any("remove" in argv for argv in calls)


def test_a_tree_whose_commits_no_pr_holds_is_named_and_kept(tmp_path):
    """8da0f9a2: two trees pushed minutes after their PR merged stood 24 days, one with
    work main never got, and no log named either."""
    long_quiet = st.STRANDED_HOURS * 3600
    said, removed = _unlanded_sweep(tmp_path, pulls()[0], long_quiet)
    path = tree(tmp_path).path
    assert said == [f"session tree carameli:fix-nightly-0919: {st.STRANDED_SAID}: {path}"]
    assert not removed
    assert _unlanded_sweep(tmp_path, pulls()[0], long_quiet - 1) == ([], False), "too soon"


def _one_tree(tmp_path, one, idle: float | None, status: str = "", own: str = "0", apply=True):
    """What one pass says of `one`, whose `git status` prints `status`, and git's calls."""
    said: list[str] = []
    calls: list[list[str]] = []
    git = on_main(own)

    def run(argv):
        calls.append(argv)
        if "diff" in argv:
            return done(1)  # a change of more than line endings
        return done(out=status) if "status" in argv else git(argv)

    checkout = tmp_path / "carameli"
    st._Sweep(checkout, apply, said.append, run, {}, lambda: [], pulls()[0]).tree(one, idle, None)
    return said, calls


LONG_QUIET = st.STRANDED_HOURS * 3600


def test_a_tree_of_uncommitted_work_nobody_is_in_is_named_and_kept(tmp_path):
    """The fleet audit of 2026-12-27: eight stood on one PC for up to three months, and
    the pass said nothing of any."""
    one = tree(tmp_path)
    said, calls = _one_tree(tmp_path, one, LONG_QUIET, " M app.py\n?? notes.txt\n")
    assert said == [f"session tree carameli:{one.path.name}: {st.UNSAVED_SAID}: {one.path}"]
    assert not any("remove" in argv for argv in calls)
    for idle in (LONG_QUIET - 1, None):
        assert _one_tree(tmp_path, one, idle, " M app.py\n")[0] == []


def test_an_edit_made_by_hand_keeps_a_tree_from_being_called_unsaved(tmp_path):
    one = tree(tmp_path)
    one.path.mkdir(parents=True)
    (one.path / "app.py").write_text("x", encoding="utf-8")
    assert _one_tree(tmp_path, one, LONG_QUIET, " M app.py\n")[0] == []
    assert st.touched_seconds(one.path, ["app.py"], now=0) < 0
    assert st.touched_seconds(one.path, ["gone.py"]) == float("inf")


def test_unsaved_work_a_session_stands_beside_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr(st, "occupied", lambda *_a, **_k: "interactive session s1 still in it")
    [line], _calls = _one_tree(tmp_path, tree(tmp_path), LONG_QUIET, "?? notes.txt\n")
    assert "interactive session s1" in line and line.endswith("-- kept")


def test_a_generated_file_alone_in_its_folder_is_still_noise(tmp_path):
    """`git status` folds a wholly untracked folder to `?? .codex/`, which kept six trees
    with nothing in them for six weeks."""
    repo = tmp_path / "repo"
    (repo / ".codex").mkdir(parents=True)
    (repo / ".codex" / "config.toml").write_text("x", encoding="utf-8")
    assert st._run(["git", "init", "--quiet", str(repo)]).returncode == 0
    assert st.changes(repo, st._run) == ([], [".codex/config.toml"])


def half_cut(tmp_path):
    return st.Tree(tree(tmp_path).path, "agent/x", "abc", True, st.INITIALIZING)


def test_the_locks_reason_is_read():
    text = "worktree C:/w/t\nHEAD 1\nbranch refs/heads/x\nlocked initializing\n"
    [found] = st.parse_trees(text)
    assert (found.locked, found.lock) == (True, st.INITIALIZING)


def test_a_checkout_git_never_finished_is_removed_once_quiet(tmp_path, monkeypatch):
    """fix-pass-rescue-1218-0450: the watchdog ended `git worktree add`, and the lock it
    left read as a session's for good."""
    monkeypatch.setattr(st, "spoken_in", lambda _path: False)
    one, half = half_cut(tmp_path), "D  app.py\n?? app.py\n"
    said, calls = _one_tree(tmp_path, one, QUIET, half)
    assert said == [f"session tree carameli:{one.path.name}: {st.HALF_CUT_SAID} -- removed"]
    [removed] = [argv for argv in calls if "remove" in argv]
    assert removed[-3:] == ["--force", "--force", str(one.path)]
    assert _one_tree(tmp_path, one, QUIET - 2, half)[0] == [], "it may be cutting it now"
    assert _one_tree(tmp_path, one, None, half)[0] == []
    [line], calls = _one_tree(tmp_path, one, QUIET, half, apply=False)
    assert line.endswith("-- would remove") and not any("remove" in argv for argv in calls)


def test_a_half_cut_tree_somebody_worked_in_is_unsaved_work(tmp_path, monkeypatch):
    one = half_cut(tmp_path)
    monkeypatch.setattr(st, "spoken_in", lambda _path: True)
    for status, own in (("?? app.py\n", "0"), ("", "1")):
        [line], calls = _one_tree(tmp_path, one, LONG_QUIET, status, own)
        assert st.UNSAVED_SAID in line and not any("remove" in argv for argv in calls)
    assert _one_tree(tmp_path, one, QUIET, "")[0][0].endswith("-- removed"), "nothing to keep"
    monkeypatch.setattr(st, "occupied", lambda *_a, **_k: "a shell still in it")
    [line], calls = _one_tree(tmp_path, one, QUIET, "")
    assert line.endswith("-- kept") and not any("remove" in argv for argv in calls)


def test_a_half_cut_tree_that_would_not_go_is_a_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(st, "discard", lambda *_a: "git worktree remove refused, and more")
    monkeypatch.setattr(st, "admin_only", lambda _path: "")
    [line], _calls = _one_tree(tmp_path, half_cut(tmp_path), QUIET, "")
    assert st.REAP_REFUSED in line


def test_discard_finishes_what_git_refused_then_unlocks_and_prunes(tmp_path):
    one, checkout = half_cut(tmp_path), tmp_path / "carameli"
    one.path.mkdir(parents=True)
    calls: list[str] = []

    def run(argv):
        calls.append(argv[4])
        return done(1 if "remove" in argv else 0)

    assert "in use" in st.discard(one, checkout, run, lambda _path: ("in use", []))
    assert calls == ["remove"]
    calls.clear()
    assert st.discard(one, checkout, run, lambda path: (path.rmdir() or "", [])) == ""
    assert calls == ["remove", "unlock", "prune"]


def test_spoken_in_reads_the_transcript_store(tmp_path, monkeypatch):
    monkeypatch.setattr(st.rc_machine, "sessions_store", lambda: tmp_path)
    assert not st.spoken_in(tmp_path / "never")
    monkeypatch.setattr(st.rc_machine, "sessions_store", lambda: tmp_path / "gone")
    assert st.spoken_in(tmp_path / "never"), "unknowable keeps the files"


def test_on_origin_reads_only_a_clean_answer(tmp_path):
    one = tree(tmp_path)
    assert st.on_origin(one, on_main("0")) and not st.on_origin(one, on_main("2"))
    assert not st.on_origin(one, lambda _argv: done(128))


def test_a_tree_with_an_open_pr_or_no_commit_of_its_own_is_not_called_stranded(tmp_path):
    long_quiet = st.STRANDED_HOURS * 3600
    is_open = lambda *args: done(
        out=json.dumps([{"merged_at": None, "state": "open"}]) if args[0] == "api" else "[]"
    )
    assert _unlanded_sweep(tmp_path, is_open, long_quiet) == ([], False)
    said: list[str] = []
    checkout = tmp_path / "carameli"
    one = st._Sweep(checkout, True, said.append, on_main("0"), {}, lambda: [], pulls()[0], 0)
    assert one.tree(tree(tmp_path), long_quiet, None) == 0
    assert said == [], "it waits for its turn in the allowance"


def test_an_unlanded_tree_nobody_could_judge_says_so(tmp_path, monkeypatch):
    """The ledger row outlives a pass that could not tell, so the pass has to say it."""
    long_quiet = st.STRANDED_HOURS * 3600
    outage = lambda *args: done(1, err="HTTP 502") if args[0] == "api" else done(out="[]")
    [line], removed = _unlanded_sweep(tmp_path, outage, long_quiet)
    assert "GitHub did not say" in line and line.endswith("-- kept") and not removed
    live = [_standing(tmp_path, kind="interactive", status="idle")]
    monkeypatch.setattr(st, "agent_sessions", lambda: live)
    [line], removed = _unlanded_sweep(tmp_path, pulls()[0], long_quiet)
    assert "interactive session s1" in line and line.endswith("-- kept") and not removed


@pytest.mark.parametrize("kind", ["older", "beside", "busy", "unknown"])
def test_an_older_copy_of_a_carried_session_is_never_offered_for_rescue(
    tmp_path, monkeypatch, kind
):
    """agent-terminal carries a session's tree between PCs. The copy left behind is quiet,
    and unsaved or unlanded, and a fixer sent at it would push the older work."""
    gone = st.carried_sessions.Gone(kind, "desk-away went on with its session")
    monkeypatch.setattr(st.carried_sessions, "gone_on", lambda path: gone)
    [unsaved], _calls = _one_tree(tmp_path, tree(tmp_path), LONG_QUIET, " M app.py\n")
    [unlanded], removed = _unlanded_sweep(tmp_path, pulls()[0], LONG_QUIET)
    for line in (unsaved, unlanded):
        assert gone.text in line and not removed
        assert not fix_stranded.UNSAVED_LINE.match(line)
        assert not fix_stranded.STRANDED_LINE.match(line)
        # A settled answer retires a row already filed; one that may change keeps it.
        assert bool(fix_stranded.UNJUDGED_TREE.match(line)) == (kind in ("busy", "unknown"))


def test_a_tree_its_merged_pr_lets_go_spends_no_empty_allowance(tmp_path):
    """The merged path needs no allowance: a tree at its PR's merged head is reaped as
    merged, and `holds_nothing` is not asked of it."""
    checkout, run, gh, calls = _checkout(tmp_path)
    said: list[str] = []
    assert st.sweep_checkout(checkout, True, said.append, run, gh, lambda p: QUIET) == 0
    assert said == ["session tree carameli:fix-nightly-0919: its PR merged at this HEAD -- reaped"]
    assert not any("rev-list" in argv for argv in calls)


def test_status_names_what_it_would_reap_and_touches_nothing(tmp_path):
    checkout, run, gh, calls = _checkout(tmp_path)
    said: list[str] = []
    assert st.sweep_checkout(checkout, False, said.append, run, gh, lambda p: QUIET) == 0
    assert said == [
        "session tree carameli:fix-nightly-0919: its PR merged at this HEAD -- would reap"
    ]
    assert not any("remove" in argv for argv in calls)


def test_apply_reaps_and_a_kept_tree_is_not_mentioned(tmp_path):
    checkout, run, gh, calls = _checkout(tmp_path)
    said: list[str] = []
    assert st.sweep_checkout(checkout, True, said.append, run, gh, lambda p: QUIET) == 0
    assert said[0].endswith("-- reaped")
    assert any(argv[-3:-1] == ["worktree", "remove"] for argv in calls)
    checkout, run, gh, _calls = _checkout(tmp_path, head="newer")
    said.clear()
    assert st.sweep_checkout(checkout, True, said.append, run, gh, lambda p: QUIET) == 0
    assert said == []


def _standing(tmp_path, **row):
    """A `claude agents --json` row of a session standing in the merged tree."""
    return {"id": "s1", "cwd": str(tree(tmp_path).path), "pid": 7, **row}


def _sweep_with(monkeypatch, tmp_path, rows, apply: bool = True):
    """One pass over the merged quiet tree while `claude agents` lists `rows`:
    `(failures, said, removed)`."""
    monkeypatch.setattr(st, "agent_sessions", lambda: rows)
    checkout, run, gh, calls = _checkout(tmp_path)
    said: list[str] = []
    found = st.sweep_checkout(checkout, apply, said.append, run, gh, lambda p: QUIET)
    removed = any(argv[-3:-1] == ["worktree", "remove"] for argv in calls)
    return found, said, removed


def test_a_live_interactive_session_keeps_its_merged_quiet_tree(tmp_path, monkeypatch):
    """4a69f5c7: an agent-terminal tab's session landed PR #141, sat idle overnight, and
    the reap took its tree -- clean, merged, twelve hours without a transcript line -- so
    its next change was made on a branch in the main checkout every tab shares."""
    live = [_standing(tmp_path, kind="interactive", status="idle")]
    found, said, removed = _sweep_with(monkeypatch, tmp_path, live)
    assert (found, removed) == (0, False)
    assert len(said) == 1 and "interactive session s1 (idle)" in said[0] and "kept" in said[0]
    _found, said, _removed = _sweep_with(monkeypatch, tmp_path, live, apply=False)
    assert "would reap" not in said[0] and "kept" in said[0]


def test_a_session_working_below_the_tree_root_keeps_it_too(tmp_path, monkeypatch):
    below = {"cwd": str(tree(tmp_path).path / "src")}
    live = [_standing(tmp_path, kind="interactive", status="busy", **below)]
    assert _sweep_with(monkeypatch, tmp_path, live)[2] is False


def test_claude_agents_not_answering_keeps_every_tree_it_would_have_cleared(tmp_path, monkeypatch):
    found, said, removed = _sweep_with(monkeypatch, tmp_path, None)
    assert (found, removed) == (0, False)
    assert "`claude agents` did not answer" in said[0] and "kept" in said[0]


def test_a_finished_background_fixer_is_stopped_and_its_tree_reaped(tmp_path, monkeypatch):
    stopped: list[str] = []
    monkeypatch.setattr(
        st.box_teardown.bg_sessions, "stop", lambda sid, run: not stopped.append(sid)
    )
    monkeypatch.setattr(st.box_teardown, "HOLDER_RELEASE_SECONDS", 0)
    idle = [_standing(tmp_path, kind="background", status="idle", state="idle")]
    found, said, removed = _sweep_with(monkeypatch, tmp_path, idle)
    assert (found, removed, stopped) == (0, True, ["s1"])
    assert said[-1].endswith("-- reaped")


def test_a_background_session_with_no_process_stands_nowhere(tmp_path, monkeypatch):
    ghost = [{"id": "g", "cwd": str(tree(tmp_path).path), "kind": "background"}]
    assert _sweep_with(monkeypatch, tmp_path, ghost)[2] is True


def test_occupied_names_who_holds_a_tree_and_stops_nobody_without_apply(tmp_path, monkeypatch):
    monkeypatch.setattr(st.box_teardown.bg_sessions, "stop", pytest_fail)
    path = tree(tmp_path).path
    idle_fixer = _standing(tmp_path, kind="background", status="idle", state="idle")
    elsewhere = {**_standing(tmp_path, kind="interactive", status="busy"), "cwd": str(tmp_path)}
    assert st.occupied(path, [idle_fixer, elsewhere], apply=False) == ""
    busy = _standing(tmp_path, kind="background", state="working", id="b2")
    assert st.occupied(path, [busy], apply=False) == "background session b2 (working) still in it"
    assert "did not answer" in st.occupied(path, None, apply=False)


def test_the_sessions_are_asked_once_per_checkout_and_only_for_a_tree_that_would_go(
    tmp_path, monkeypatch
):
    asked: list[int] = []
    monkeypatch.setattr(st, "agent_sessions", lambda: asked.append(1) or [])
    checkout, run, gh, _calls = _checkout(tmp_path, head="newer")
    st.sweep_checkout(checkout, True, print, run, gh, lambda p: QUIET)
    assert asked == []
    listing = st.Listing()
    assert listing() == [] and listing() == [] and asked == [1]


def test_agent_sessions_reads_the_listing_and_a_timeout_is_no_answer(monkeypatch):
    row = {"kind": "interactive", "cwd": "C:/x", "status": "idle", "pid": 1}
    answers = iter([done(out=json.dumps([row])), done(st.sweep.TIMED_OUT)])
    seen: list[tuple[list[str], float]] = []
    monkeypatch.undo()  # the autouse stand-in, so the real one is under test
    monkeypatch.setattr(
        st.sweep, "run_bounded", lambda argv, bound: seen.append((argv, bound)) or next(answers)
    )
    assert st.agent_sessions() == [row]
    assert st.agent_sessions() is None
    assert seen[0] == (["claude", "agents", "--json"], st.PROBE_TIMEOUT)


def _serving(checkout, one, listing_stacks: str, ps_code: int = 0):
    """`run` for a checkout whose engine lists `listing_stacks` as running."""
    listing = porcelain(
        (str(checkout), "master", "000", False), (str(one.path), one.branch, "abc", False)
    )
    calls: list[list[str]] = []

    def run(argv):
        calls.append(argv)
        if argv[-2:] == ["list", "--porcelain"]:
            return done(out=listing)
        if argv[:2] == ["docker", "ps"]:
            return done(ps_code, out=listing_stacks)
        return done()

    return run, calls


def _gh(one):
    return lambda path: (
        lambda *args: done(out=json.dumps([{"headRefName": one.branch, "headRefOid": "abc"}]))
    )


def test_a_stack_under_the_projects_own_name_keeps_its_merged_tree(tmp_path):
    """74eb1164: productivity-tracker's long-lived stack was brought up from a session
    tree, under the project's own name, so `down_stack` rightly never downs it -- and the
    reap then removed the tree and the bind mount from under the running containers."""
    checkout = tmp_path / "carameli"
    one = tree(tmp_path)
    stacks = f"carameli\t{one.path}\n"
    run, calls = _serving(checkout, one, stacks)
    said: list[str] = []

    failures = st.sweep_checkout(checkout, True, said.append, run, _gh(one), lambda _: QUIET)

    assert failures == 0
    assert not [c for c in calls if "remove" in c or "down" in c], "tree and stack both stand"
    assert len(said) == 1 and "kept" in said[0] and "carameli" in said[0]
    assert st.running_stacks(one, checkout, run) == ["carameli"]


def test_the_trees_own_stack_still_comes_down_with_it(tmp_path):
    """The tree's own `COMPOSE_PROJECT_NAME` is the throwaway copy the reap exists to
    remove (`carameli-fix-nightly-0919`, 1.3 GB for days), and running does not save it."""
    checkout = tmp_path / "carameli"
    one = tree(tmp_path)
    one.path.mkdir(parents=True)
    own = "carameli-fix"
    (one.path / ".env").write_text(f"COMPOSE_PROJECT_NAME={own}\n", encoding="utf-8")
    run, calls = _serving(checkout, one, f"{own}\t{one.path}\n")

    failures = st.sweep_checkout(checkout, True, lambda _: None, run, _gh(one), lambda _: QUIET)

    assert failures == 0
    assert ["docker", "compose", "-p", own, "down", "-v"] in calls
    assert any("remove" in call for call in calls)


def test_only_a_stack_working_from_the_tree_holds_it(tmp_path):
    checkout = tmp_path / "carameli"
    one = tree(tmp_path)
    elsewhere = f"carameli\t{checkout}\nother\t{one.path}-2\n\n"
    run, _ = _serving(checkout, one, elsewhere)
    assert st.running_stacks(one, checkout, run) == []
    spelled = f"carameli\t{str(one.path).upper()}\\deploy\n"
    run, _ = _serving(checkout, one, spelled)
    assert st.running_stacks(one, checkout, run) == ["carameli"], "any case, or a subdirectory"


def test_a_backslash_in_the_engines_path_separates_on_a_posix_host_too(monkeypatch):
    """The label is the engine's spelling, not this host's, so `Path` cannot read it: on
    POSIX a backslash is a filename character and the subdirectory never matched."""
    monkeypatch.setattr(st, "Path", PurePosixPath)
    monkeypatch.setattr(st, "compose_name", lambda _: "")
    one = st.Tree(path=PurePosixPath("/w/.claude/worktrees/x"), branch="b", head="h", locked=False)
    listed = "carameli\t/w/.claude/worktrees/x\\deploy\n"
    assert st.running_stacks(one, PurePosixPath("/w"), lambda _: done(out=listed)) == ["carameli"]


def test_an_engine_that_cannot_list_containers_runs_no_stack(tmp_path):
    """A stopped engine serves nothing, and asking that of every machine with no Docker
    would otherwise keep each merged tree there for good."""
    checkout = tmp_path / "carameli"
    one = tree(tmp_path)
    run, calls = _serving(checkout, one, "", ps_code=1)
    assert st.running_stacks(one, checkout, run) == []
    assert st.sweep_checkout(checkout, True, lambda _: None, run, _gh(one), lambda _: QUIET) == 0
    assert any("remove" in call for call in calls)


def test_a_status_pass_names_the_tree_a_stack_keeps(tmp_path):
    checkout = tmp_path / "carameli"
    one = tree(tmp_path)
    run, _ = _serving(checkout, one, f"carameli\t{one.path}\n")
    said: list[str] = []
    st.sweep_checkout(checkout, False, said.append, run, _gh(one), lambda _: QUIET)
    assert len(said) == 1 and "would reap" not in said[0] and "kept" in said[0]


def test_an_unreadable_pr_list_keeps_everything_and_says_so(tmp_path):
    checkout, run, _gh, calls = _checkout(tmp_path)
    said: list[str] = []
    gh = lambda path: lambda *args: done(1)
    assert st.sweep_checkout(checkout, True, said.append, run, gh, lambda p: QUIET) == 0
    assert "could not be read" in said[0]
    assert not any("remove" in argv for argv in calls)


def test_idle_seconds_reads_the_transcript_store(tmp_path):
    store = tmp_path / "store"
    target = tmp_path / "w"
    (store / st.rc_machine.slug(target)).mkdir(parents=True)
    transcript = store / st.rc_machine.slug(target) / "s.jsonl"
    transcript.write_text("{}", "utf-8")
    mtime = transcript.stat().st_mtime
    assert st.idle_seconds(target, store, now=mtime + 10) == 10
    assert st.idle_seconds(target, tmp_path / "missing") is None


def test_a_tree_no_transcript_names_is_as_old_as_its_cut(tmp_path):
    """3649c5a3: agent-terminal cut `local-cd37bc73` for a local client, which writes no
    Claude transcript, and the reaper read "never heard of" as idle for ever: eight
    minutes later it deleted the tree under the running client."""
    store = tmp_path / "store"
    store.mkdir()
    target = tmp_path / "local-cd37bc73"
    target.mkdir()
    link = target / ".git"
    link.write_text("gitdir: elsewhere", "utf-8")
    os.utime(link, (1000, 1000))
    assert st.idle_seconds(target, store, now=1480) == 480
    link.unlink()
    os.utime(target, (2000, 2000))
    assert st.idle_seconds(target, store, now=2060) == 60, "a husk is as old as its removal"
    target.rmdir()
    assert st.idle_seconds(target, store, now=2060) == 2060, "gone: the store's answer stands"


def test_a_process_no_session_list_names_keeps_its_tree_and_its_husk(tmp_path, monkeypatch):
    """The other half of 3649c5a3: quiet past the cut, the client still stood there, so
    git emptied the tree, was refused its root, and the scheduled job failed."""
    checkout, run, gh, calls = _checkout(tmp_path)
    monkeypatch.setattr(st.box_teardown, "stood_in", lambda path: True)
    said: list[str] = []
    assert st.sweep_checkout(checkout, True, said.append, run, gh, lambda p: QUIET) == 0
    assert not any("remove" in argv for argv in calls)
    assert len(said) == 1 and st.UNLISTED in said[0] and said[0].endswith("-- kept")
    husked, _root, listed = _husks(tmp_path / "other")
    removed, remove = _remover("being used by another process")
    said.clear()
    idle = lambda path: QUIET if path.name == "husk-0928" else 60
    assert st.sweep_husks(husked, listed, True, said.append, idle, remove) == 0
    assert removed == [] and st.UNLISTED in said[0] and said[0].endswith("-- kept")


def test_a_fixer_the_reap_would_stop_is_not_an_unlisted_process(tmp_path, monkeypatch):
    monkeypatch.setattr(st.box_teardown, "stood_in", lambda path: True)
    path = tree(tmp_path).path
    fixer = _standing(tmp_path, kind="background", status="idle", state="idle")
    assert st.occupied(path, [fixer], apply=False) == ""
    assert st.occupied(path, [], apply=False) == f"{st.UNLISTED} still in it"


def test_sweep_root_walks_each_registered_checkout_and_survives_a_bad_registry(
    tmp_path, monkeypatch
):
    import project_registry

    monkeypatch.setattr(
        project_registry,
        "all_projects",
        lambda *_a, **_k: project_registry.parse_registry("projects = ["),
    )
    assert st.sweep_root(tmp_path, False, print) == 0
    monkeypatch.setattr(project_registry, "all_projects", lambda *_a, **_k: ["not-a-repo"])
    (tmp_path / "not-a-repo").mkdir()
    walked: list[Path] = []
    monkeypatch.setattr(
        st, "sweep_checkout", lambda path, apply, say, **_kw: walked.append(path) or 0
    )
    assert st.sweep_root(tmp_path, True, print) == 0
    assert walked == [tmp_path / "not-a-repo"]
