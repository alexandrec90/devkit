"""`scripts/fix_ledger.py`: the keys, the file, and what the ledger says about a decision."""

from __future__ import annotations

import datetime as _dt
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import fix_ledger
import fix_plan

NOW = _dt.datetime(2026, 9, 18, 12, 0, tzinfo=_dt.UTC)


def failure(**fields) -> fix_plan.Failure:
    base: dict[str, Any] = {
        "kind": fix_plan.PR,
        "project": "carameli",
        "number": 412,
        "title": "T",
        "url": "u",
        "head": "agent/x-0917",
        "base": "main",
        "sha": "abc123",
        "reason": "1 check failing",
        "signature": ("tests/test_x.py::t",),
    }
    base.update(fields)
    return fix_plan.Failure(**base)


# --- the keys -------------------------------------------------------------------------


def test_the_key_names_the_failure_at_the_commit_it_was_seen_on():
    """A fix that pushed a new sha and is still red is a new key: worth a second look.
    The same sha under the same signature is the same dispatch."""
    same = fix_ledger.failure_key(failure())
    assert same == fix_ledger.failure_key(failure(title="renamed"))
    assert same != fix_ledger.failure_key(failure(sha="def456"))
    assert same != fix_ledger.failure_key(failure(signature=("tests/t.py::other",)))
    assert same.startswith("pr:carameli:412:abc123:")


def test_a_nightly_is_keyed_by_its_run():
    nightly = failure(kind=fix_plan.NIGHTLY, sha="", run_id="4242", number=7)
    assert fix_ledger.failure_key(nightly).startswith("nightly:carameli:7:4242:")


def test_a_nightly_read_at_its_bases_tip_is_keyed_there():
    """A re-run of an old red run is made once per tip, and again once the tip moves."""
    fields = {"kind": fix_plan.NIGHTLY, "sha": "old", "run_id": "4242", "number": 7}
    assert fix_ledger.failure_key(failure(**fields, tip="tip1")).startswith(
        "nightly:carameli:7:tip1:"
    )
    assert fix_ledger.failure_key(failure(**fields, tip="tip2")).startswith(
        "nightly:carameli:7:tip2:"
    )


def test_a_medium_red_stays_under_one_key_as_the_tip_moves():
    """Every merge after the first sighting would otherwise be a new key, and a second
    session sent while the first still works."""
    fields = {
        "kind": fix_plan.LOCAL,
        "number": 0,
        "workflow": fix_plan.MEDIUM_TIER,
        "sha": "run",
        "first_seen": "first",
    }
    one, two = (fix_ledger.failure_key(failure(**fields, tip=tip)) for tip in ("t1", "t2"))
    assert one == two
    assert one.startswith(f"local:carameli:{fix_ledger.MEDIUM_TARGET}:first:")


def _medium_decision(*signature: str) -> fix_plan.Decision:
    red = failure(
        kind=fix_plan.LOCAL,
        number=0,
        workflow=fix_plan.MEDIUM_TIER,
        sha="s",
        signature=signature,
    )
    return fix_plan.Decision(fix_plan.DISPATCH, "n", (red,))


def test_a_project_s_open_medium_session_is_found_whatever_its_signature():
    now = _dt.datetime(2026, 11, 6, 12, 0, tzinfo=_dt.UTC)
    first = _medium_decision("t::x")
    ledger = {fix_ledger.decision_key(first): {"when": now.isoformat(), "sent": 1}}
    wider = _medium_decision("t::x", "t::flaky")
    assert fix_ledger.open_medium_session(wider, ledger, now) == now.isoformat()
    later = now + fix_ledger.RESEND_AFTER
    assert fix_ledger.open_medium_session(wider, ledger, later) == ""
    blocked = {key: {**entry, "blocked": "no"} for key, entry in ledger.items()}
    assert fix_ledger.open_medium_session(wider, blocked, now) == ""
    pr = fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(),))
    assert fix_ledger.open_medium_session(pr, ledger, now) == ""


def _branch_decision(sha: str, *signature: str) -> fix_plan.Decision:
    red = failure(kind=fix_plan.BRANCH, number=0, head="", sha=sha, signature=signature)
    return fix_plan.Decision(fix_plan.DISPATCH, "n", (red,))


def test_one_session_at_a_time_works_on_one_branch_failure_whatever_the_commit(tmp_path):
    """Every merge over a red main is judged red too, under a new key."""
    path, now = tmp_path / "dispatch.json", _dt.datetime(2026, 11, 25, 12, 0, tzinfo=_dt.UTC)
    first, again = _branch_decision("a", "t::x"), _branch_decision("b", "t::x")
    key = fix_ledger.decision_key(first)
    fix_ledger.record(path, key, "n", now, fix_ledger.problem_key(first))
    ledger = fix_ledger.read_ledger(path)
    assert fix_ledger.already_sent(again, ledger, now) == ""
    assert fix_ledger.open_branch_session(again, ledger, now) == now.isoformat()
    later = now + fix_ledger.BRANCH_SETTLE
    assert fix_ledger.open_branch_session(again, ledger, later) == "", "the fix did not take"
    other = _branch_decision("b", "t::y")
    assert fix_ledger.open_branch_session(other, ledger, now) == "", "another failure"
    dead = {key: {**ledger[key], "dead": "no"}}
    assert fix_ledger.open_branch_session(again, dead, now) == ""
    pr = fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(),))
    assert fix_ledger.open_branch_session(pr, ledger, now) == ""


def test_a_fixer_at_a_branch_is_found_whatever_commit_or_signature_it_went_at(tmp_path):
    """A merge that adds one more failure to a red main changes the signature under the
    fixer still at the first; a revert must not read that as nobody working it."""
    path, now = tmp_path / "dispatch.json", _dt.datetime(2026, 11, 26, 12, 0, tzinfo=_dt.UTC)
    first = _branch_decision("a", "t::x")
    fix_ledger.record(path, fix_ledger.decision_key(first), "n", now)
    ledger = fix_ledger.read_ledger(path)
    wider = failure(kind=fix_plan.BRANCH, number=0, head="", sha="c", signature=("t::x", "t::y"))
    assert fix_ledger.fixer_at_branch(wider, ledger, now) == now.isoformat()
    later = now + fix_ledger.BRANCH_SETTLE
    assert fix_ledger.fixer_at_branch(wider, ledger, later) == "", "past its settle window"
    elsewhere = failure(kind=fix_plan.BRANCH, number=0, head="", project="roguelike")
    assert fix_ledger.fixer_at_branch(elsewhere, ledger, now) == "", "another project"
    for flag in ("dead", "blocked"):
        flagged = {key: {**entry, flag: "no"} for key, entry in ledger.items()}
        assert fix_ledger.fixer_at_branch(wider, flagged, now) == "", flag
    rerun = fix_plan.Decision(fix_plan.RERUN, "n", first.failures)
    free = {fix_ledger.decision_key(rerun): {"when": now.isoformat(), "sent": 1}}
    assert fix_ledger.fixer_at_branch(wider, free, now) == "", "a re-run is no session"
    assert fix_ledger.fixer_at_branch(failure(), ledger, now) == "", "a PR is not a branch"


def test_a_local_e2e_red_keeps_its_key_shape():
    key = fix_ledger.failure_key(
        failure(kind=fix_plan.LOCAL, number=0, workflow="Local E2E", sha="s", tip="t")
    )
    assert key.startswith("local:carameli:0:t:")


def test_a_refused_commit_is_keyed_by_its_branch_so_each_tree_is_its_own_problem(tmp_path):
    """787d0750: every refused commit was target `0`, so social-scraper's
    happy-drifting-sprout, refused by detect-secrets, was filed fixers-exhausted with no
    fixer ever sent at it -- the two attempts had gone to other trees' detect-secrets
    refusals. A retry of one tree's intent is still the same problem."""

    def refused(branch: str, digest: str) -> fix_plan.Decision:
        fields = {"kind": fix_plan.COMMIT, "number": 0, "head": branch, "sha": digest}
        sig = ("fixers refused: Detect secrets....Failed",)
        return fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(**fields, signature=sig),))

    path = tmp_path / "dispatch.json"
    for branch, digest in (("worktree-a", "64e09c"), ("worktree-b", "9f0312")):
        sent = refused(branch, digest)
        fix_ledger.record(
            path, fix_ledger.decision_key(sent), "n", NOW, fix_ledger.problem_key(sent)
        )
    ledger = fix_ledger.read_ledger(path)
    assert fix_ledger.attempts(refused("worktree-happy-drifting-sprout", "9fbc9e"), ledger) == 0
    assert fix_ledger.attempts(refused("worktree-a", "rewritten"), ledger) == 1
    assert fix_ledger.failure_key(refused("worktree-a", "64e09c").failures[0]).startswith(
        "commit:carameli:worktree-a:64e09c:"
    )
    assert fix_ledger.target(failure()) == "412", "a PR is still its number"


def test_a_key_says_which_kind_of_failure_it_names():
    assert fix_ledger.key_kind(fix_ledger.failure_key(failure())) == fix_plan.PR
    assert fix_ledger.key_kind("ledger:devkit:0:abc:def") == fix_plan.LEDGER
    assert fix_ledger.key_kind("upstream:2:abc") == fix_plan.UPSTREAM


def test_an_upstream_decision_is_one_key_for_the_group():
    group = (failure(project="a", number=1), failure(project="b", number=2))
    decision = fix_plan.Decision(fix_plan.UPSTREAM, "n", group)
    key = fix_ledger.decision_key(decision)
    assert key.startswith("upstream:2:")
    reordered = fix_plan.Decision(fix_plan.UPSTREAM, "n", group[::-1])
    assert fix_ledger.decision_key(reordered) == key
    repushed = fix_plan.Decision(
        fix_plan.UPSTREAM, "n", (group[0], failure(project="b", number=2, sha="new"))
    )
    assert fix_ledger.decision_key(repushed) != key


def test_a_ledger_sweep_is_upstream_as_much_as_a_folded_group():
    """A sweep of the ledger alone is one failure sent upstream, keyed
    `ledger:...:upstream`; a prefix test read it as no devkit session, and 0926-16, -17
    and -18 were each sent while the one before was still working."""
    sweep = fix_plan.Decision(
        fix_plan.UPSTREAM, "n", (failure(kind=fix_plan.LEDGER, project="devkit", number=0),)
    )
    assert fix_ledger.is_upstream(fix_ledger.decision_key(sweep))
    assert fix_ledger.is_upstream("ledger:devkit:0:895d547878e6:6f7d5e150831:upstream")
    assert fix_ledger.is_upstream("upstream:2:abc")
    assert not fix_ledger.is_upstream("pr:devkit:422:acd85b:c2eb1e:resolve")
    assert not fix_ledger.is_upstream("")


def test_a_single_decision_is_keyed_as_its_failure_under_the_action_taken():
    """The action is in the key because the pass's decision can change while the failure
    does not: devkit #381 was dispatched at its head sha under the wrong action, and the
    corrected pass has to be able to send the resolver at that very sha."""
    decision = fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(),))
    assert fix_ledger.decision_key(decision).startswith(fix_ledger.failure_key(failure()) + ":")
    assert fix_ledger.decision_key(decision).endswith(":" + fix_plan.DISPATCH)
    resolve = fix_plan.Decision(fix_plan.RESOLVE, "n", (failure(),))
    assert fix_ledger.decision_key(resolve) != fix_ledger.decision_key(decision)


# --- the file -------------------------------------------------------------------------


def test_the_ledger_records_and_answers_the_second_click(tmp_path):
    path = tmp_path / "boxes" / "dispatch.json"
    decision = fix_plan.Decision(fix_plan.DISPATCH, "1 check failing", (failure(),))
    assert fix_ledger.already_sent(decision, fix_ledger.read_ledger(path)) == ""
    fix_ledger.record(path, fix_ledger.decision_key(decision), decision.note, NOW)
    ledger = fix_ledger.read_ledger(path)
    assert fix_ledger.already_sent(decision, ledger) == "2026-09-18T12:00:00+00:00"
    assert ledger[fix_ledger.decision_key(decision)]["what"] == "1 check failing"


def test_a_sourced_entry_keeps_every_send_and_a_day_counts_them_all(tmp_path):
    """`when` is only the newest send: a key re-sent after `RESEND_AFTER` is two sends in
    one day, and a daily cap that read `when` would count it once."""
    path = tmp_path / "dispatch.json"
    for hours in (30, 7, 1):
        stamp = NOW - _dt.timedelta(hours=hours)
        fix_ledger.record(path, "dependabot:a:0:?:d:dispatch", "n", stamp, source="dependabot")
    fix_ledger.record(path, "pr:b:1:s:d:dispatch", "n", NOW)
    ledger = fix_ledger.read_ledger(path)
    entry = ledger["dependabot:a:0:?:d:dispatch"]
    assert entry["sent"] == 3 and entry["source"] == "dependabot" and len(entry["at"]) == 3
    assert "source" not in ledger["pr:b:1:s:d:dispatch"], "an unsourced entry is as before"
    day_ago = NOW - _dt.timedelta(hours=24)
    assert fix_ledger.sent_since(ledger, "dependabot", day_ago) == 2
    assert fix_ledger.sent_since(ledger, "other", day_ago) == 0
    for _ in range(fix_ledger.AT_KEEP + 2):
        fix_ledger.record(path, "dependabot:a:0:?:d:dispatch", "n", NOW, source="dependabot")
    kept = fix_ledger.read_ledger(path)["dependabot:a:0:?:d:dispatch"]["at"]
    assert len(kept) == fix_ledger.AT_KEEP


def test_a_free_action_stamped_under_a_source_is_not_counted_as_a_session(tmp_path):
    """Before `fix_budget.source` left them unsourced, branch updates were stamped as
    Dependabot sends; a ledger that still holds them must not spend the cap on them."""
    path = tmp_path / "dispatch.json"
    for action in (*fix_plan.NO_SESSION, fix_plan.RESOLVE):
        fix_ledger.record(path, f"pr:c:446:s:d:{action}", "n", NOW, source="dependabot")
    since = NOW - _dt.timedelta(hours=24)
    assert fix_ledger.sent_since(fix_ledger.read_ledger(path), "dependabot", since) == 1


def test_a_corrupt_ledger_is_empty_rather_than_a_traceback(tmp_path):
    path = tmp_path / "dispatch.json"
    path.write_text("{not json", encoding="utf-8")
    assert fix_ledger.read_ledger(path) == {}
    path.write_text("[1, 2]", encoding="utf-8")
    assert fix_ledger.read_ledger(path) == {}


def test_the_problem_key_is_the_decision_key_without_its_commit():
    at_a = fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(sha="a1"),))
    at_b = fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(sha="b2"),))
    other = fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(sha="b2", signature=("t::u",)),))
    assert fix_ledger.decision_key(at_a) != fix_ledger.decision_key(at_b)
    assert fix_ledger.problem_key(at_a) == fix_ledger.problem_key(at_b)
    assert fix_ledger.problem_key(at_a) != fix_ledger.problem_key(other)
    key = fix_ledger.decision_key(at_a)
    assert fix_ledger.problem_of(key, {}) == fix_ledger.problem_key(at_a), "derived when unrecorded"
    assert fix_ledger.problem_of("upstream:2:abc", {}) == "", "a group cannot be derived"
    group = (failure(project="a", sha="1"), failure(project="b", sha="2"))
    moved = (failure(project="a", sha="3"), failure(project="b", sha="2"))
    assert fix_ledger.problem_key(
        fix_plan.Decision(fix_plan.UPSTREAM, "n", group)
    ) == fix_ledger.problem_key(fix_plan.Decision(fix_plan.UPSTREAM, "n", moved))


def test_attempts_count_every_commit_of_one_problem(tmp_path):
    path = tmp_path / "dispatch.json"
    for sha in ("a1", "b2"):
        decision = fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(sha=sha),))
        fix_ledger.record(
            path, fix_ledger.decision_key(decision), "n", NOW, fix_ledger.problem_key(decision)
        )
    ledger = fix_ledger.read_ledger(path)
    later = fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(sha="c3"),))
    assert fix_ledger.attempts(later, ledger) == 2
    unrelated = fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(number=9),))
    assert fix_ledger.attempts(unrelated, ledger) == 0


def test_a_refused_intent_is_its_trees_problem_not_its_projects(tmp_path):
    """A refused COMMIT is keyed by its branch (`target`), so every refusal one hook
    gives a project is not one problem: social-scraper's intent of 10-08 was escalated
    as "2 fixer session(s) left it red and unchanged" on the strength of two sessions
    sent at other intents, in other trees, on 10-03 and 10-05 -- and none at it. The
    same holds for an entry whose problem is derived from its key."""
    path = tmp_path / "dispatch.json"
    refused = ("commit stage refused at fixers: fixers refused: Detect secrets....Failed",)

    def intent(tree: str) -> fix_plan.Decision:
        fields = {"kind": fix_plan.COMMIT, "number": 0, "head": tree, "sha": f"{tree}-digest"}
        return fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(**fields, signature=refused),))

    for tree in ("worktree-a", "worktree-b"):
        earlier = intent(tree)
        fix_ledger.record(
            path, fix_ledger.decision_key(earlier), "n", NOW, fix_ledger.problem_key(earlier)
        )
    ledger = fix_ledger.read_ledger(path)
    new = intent("worktree-c")
    assert fix_ledger.attempts(new, ledger) == 0
    assert fix_ledger.attempts(earlier, ledger) == 1, "each intent still counts its own"
    unrecorded = {k: {"when": v["when"], "sent": v["sent"]} for k, v in ledger.items()}
    assert fix_ledger.attempts(new, unrecorded) == 0, "nor when derived from the key"
    assert fix_ledger.problem_of(fix_ledger.decision_key(new), {}) == fix_ledger.problem_key(new)


def test_a_blocked_report_stands_after_the_sha_moves(tmp_path):
    """The blocker a fixer named does not go away because somebody pushed."""
    path = tmp_path / "dispatch.json"
    first = fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(sha="a1"),))
    key = fix_ledger.decision_key(first)
    fix_ledger.record(path, key, "n", NOW, fix_ledger.problem_key(first))
    fix_ledger.mark_blocked(path, key, "needs a database")
    moved = fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(sha="b2"),))
    assert fix_ledger.blocked_reason(moved, fix_ledger.read_ledger(path)) == "needs a database"


def test_a_dispatch_older_than_the_resend_window_is_sent_again(tmp_path):
    """A background session that died on a permission prompt left a ledger entry that
    blocked its key forever, and the record said "already dispatched" for a week."""
    path = tmp_path / "dispatch.json"
    decision = fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(),))
    fix_ledger.record(path, fix_ledger.decision_key(decision), "n", NOW)
    ledger = fix_ledger.read_ledger(path)
    assert fix_ledger.already_sent(decision, ledger, NOW + _dt.timedelta(hours=5))
    assert fix_ledger.already_sent(decision, ledger, NOW + fix_ledger.RESEND_AFTER) == ""
    assert fix_ledger.already_sent(decision, ledger), "with no clock, the entry stands"


def test_a_resent_key_counts_its_sessions_against_the_problem(tmp_path):
    """The entry counts its sessions, and they count toward `ATTEMPTS`: a failure whose
    session dies every day buys at most that many before it is escalated -- never a
    "needs a human" at the key, which is what this used to answer."""
    path = tmp_path / "dispatch.json"
    decision = fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(),))
    key = fix_ledger.decision_key(decision)
    fix_ledger.record(path, key, "n", NOW)
    assert fix_ledger.read_ledger(path)[key]["sent"] == 1
    later = NOW + fix_ledger.RESEND_AFTER
    assert fix_ledger.already_sent(decision, fix_ledger.read_ledger(path), later) == ""
    fix_ledger.record(path, key, "n", later)
    ledger = fix_ledger.read_ledger(path)
    assert fix_ledger.attempts(decision, ledger) == 2 == fix_ledger.ATTEMPTS
    assert fix_ledger.last_sent(decision, ledger) == later.isoformat(timespec="seconds")
    assert fix_ledger.sends({"when": "2026-09-01"}) == 1, "an entry from before the count"
    assert fix_ledger.sends({"sent": "junk"}) == 1 and fix_ledger.sends(None) == 0


def test_a_dead_session_frees_its_key_at_once_and_is_marked_once(tmp_path):
    path = tmp_path / "dispatch.json"
    decision = fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(),))
    key = fix_ledger.decision_key(decision)
    fix_ledger.record(path, key, "n", NOW)
    assert fix_ledger.already_sent(decision, fix_ledger.read_ledger(path), NOW)
    assert fix_ledger.mark_dead(path, key, "never started")
    assert not fix_ledger.mark_dead(path, key, "never started"), "one verdict per dispatch"
    assert fix_ledger.already_sent(decision, fix_ledger.read_ledger(path), NOW) == ""


def test_a_live_send_is_found_by_the_id_and_the_project_it_was_sent_at(tmp_path):
    path = tmp_path / "dispatch.json"
    one = failure(number=1, signature=("health::check::radio::a",))
    two = failure(number=2, signature=("health::check::radio::b",), claims=("ledger-x",))
    three = failure(number=3, project="tvshell", signature=("tests/t.py::c",))
    alone = fix_plan.Decision(fix_plan.DISPATCH, "n", (one,))
    group = fix_plan.Decision(fix_plan.UPSTREAM, "n", (two, three))
    update = fix_plan.Decision(fix_plan.UPDATE, "n", (failure(number=4, signature=("u",)),))
    for decision in (alone, group, update):
        fix_ledger.record_sent(path, decision, NOW)
    ledger = fix_ledger.read_ledger(path)
    for name in ("health::check::radio::a", "health::check::radio::b", "tests/t.py::c"):
        assert fix_ledger.sent_at_finding(ledger, name)
        assert fix_ledger.sent_at_finding(ledger, name, NOW)
        assert not fix_ledger.sent_at_finding(ledger, name, NOW + _dt.timedelta(seconds=1))
    assert not fix_ledger.sent_at_finding(ledger, "u"), "an update opens no session"
    live = fix_ledger.live_sends({**ledger, "junk": "x", "bad": {"when": "never"}})
    assert len(live) == 2
    assert {p for _, key, e in live for p in fix_ledger.projects_of(key, e)} >= {"tvshell"}
    assert [e["claims"] for _, _, e in live if "claims" in e] == [["ledger-x"]]
    fix_ledger.mark_dead(path, fix_ledger.decision_key(alone), "never started")
    ledger = fix_ledger.read_ledger(path)
    assert not fix_ledger.sent_at_finding(ledger, "health::check::radio::a")


def test_never_sent_reads_a_session_sent_alone_in_a_group_or_dead(tmp_path):
    path = tmp_path / "dispatch.json"
    alone, one, two = (failure(number=n) for n in (1, 2, 3))
    assert fix_ledger.never_sent(alone, {})
    decision = fix_plan.Decision(fix_plan.DISPATCH, "n", (alone,))
    fix_ledger.record_sent(path, decision, NOW)
    fix_ledger.record_sent(path, fix_plan.Decision(fix_plan.UPSTREAM, "n", (one, two)), NOW)
    ledger = fix_ledger.read_ledger(path)
    assert [fix_ledger.never_sent(f, ledger) for f in (alone, one, two)] == [False] * 3
    assert fix_ledger.never_sent(failure(number=4), ledger)
    assert fix_ledger.never_sent(alone, {**ledger, fix_ledger.decision_key(decision): "junk"})
    fix_ledger.mark_dead(path, fix_ledger.decision_key(decision), "never started")
    assert fix_ledger.never_sent(alone, fix_ledger.read_ledger(path)), "a dead one sent nobody"


def test_a_session_a_restart_took_frees_its_key_and_spends_no_attempt(tmp_path):
    """#480 and #482's resolvers died in a power-off, and the send each had counted as
    its conflict's one blind attempt: both PRs were escalated with nobody having tried."""
    path = tmp_path / "dispatch.json"
    decision = fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(),))
    key = fix_ledger.decision_key(decision)
    fix_ledger.record(path, key, "n", NOW)
    fix_ledger.record(path, key, "n", NOW)
    assert fix_ledger.mark_interrupted(path, key, "stopped by a restart")
    assert not fix_ledger.mark_interrupted(path, key, "stopped by a restart"), "one verdict"
    ledger = fix_ledger.read_ledger(path)
    assert fix_ledger.already_sent(decision, ledger, NOW) == ""
    assert fix_ledger.attempts(decision, ledger) == 1, "the first send still counts"
    fix_ledger.record(path, key, "n", NOW)
    assert fix_ledger.attempts(decision, fix_ledger.read_ledger(path)) == 2
    assert not fix_ledger.mark_interrupted(path, "never-sent", "stopped by a restart")


def test_a_send_taken_back_comes_off_the_daily_cap_too(tmp_path):
    """social-scraper #90 and #91's fixers were both refused at login on 2026-10-18: their
    sends came back to `attempts` but stayed in `sent_since`, and the Dependabot cap held
    both PRs -- every Dependabot red on the machine -- for the rest of the day."""
    path = tmp_path / "dispatch.json"
    decision = fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(),))
    key = fix_ledger.decision_key(decision)
    day = NOW - _dt.timedelta(hours=24)
    fix_ledger.record(path, key, "n", NOW - _dt.timedelta(hours=8), source=fix_plan.DEPENDABOT)
    fix_ledger.record(path, key, "n", NOW, source=fix_plan.DEPENDABOT)
    assert fix_ledger.sent_since(fix_ledger.read_ledger(path), fix_plan.DEPENDABOT, day) == 2
    assert fix_ledger.mark_interrupted(path, key, "logged out")
    ledger = fix_ledger.read_ledger(path)
    assert fix_ledger.sent_since(ledger, fix_plan.DEPENDABOT, day) == 1, "the earlier send stands"
    assert fix_ledger.sends(ledger[key]) == 1
    unsourced = "pr:carameli:7:abc:d:dispatch"
    fix_ledger.record(path, unsourced, "n", NOW)
    assert fix_ledger.mark_interrupted(path, unsourced, "logged out"), "no `at` to take from"
    assert "at" not in fix_ledger.read_ledger(path)[unsourced]


def test_since_makes_everything_before_a_resolved_escalation_history(tmp_path):
    """Once the devkit session resolves what a problem was escalated as, the problem
    starts over: its sessions, its block and its in-flight entry are all before it."""
    path = tmp_path / "dispatch.json"
    decision = fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(),))
    key = fix_ledger.decision_key(decision)
    fix_ledger.record(path, key, "n", NOW)
    fix_ledger.mark_blocked(path, key, "no database")
    ledger = fix_ledger.read_ledger(path)
    resolved = (NOW + _dt.timedelta(hours=1)).isoformat(timespec="seconds")
    assert fix_ledger.attempts(decision, ledger) == 1
    assert fix_ledger.attempts(decision, ledger, resolved) == 0
    assert fix_ledger.blocked_reason(decision, ledger) == "no database"
    assert fix_ledger.blocked_reason(decision, ledger, resolved) == ""
    assert fix_ledger.already_sent(decision, ledger, NOW, resolved) == ""
    before = (NOW - _dt.timedelta(hours=1)).isoformat(timespec="seconds")
    assert fix_ledger.attempts(decision, ledger, before) == 1, "only what came before it"


def test_a_wait_is_remembered_per_problem_newest_first_and_is_not_a_block(tmp_path):
    path = tmp_path / "dispatch.json"
    first = fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(sha="a1"),))
    later = fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(sha="b2"),))
    assert not fix_ledger.mark_waiting(path, fix_ledger.decision_key(first), "u/1")
    fix_ledger.record(path, fix_ledger.decision_key(first), "n", NOW)
    fix_ledger.record(path, fix_ledger.decision_key(later), "n", NOW + _dt.timedelta(hours=1))
    assert fix_ledger.waiting_on(later, fix_ledger.read_ledger(path)) == ""
    assert fix_ledger.mark_waiting(path, fix_ledger.decision_key(first), "u/1")
    assert fix_ledger.mark_waiting(path, fix_ledger.decision_key(later), "u/2")
    ledger = fix_ledger.read_ledger(path)
    assert fix_ledger.waiting_on(first, ledger) == "u/2", "the newest session's word"
    assert fix_ledger.blocked_reason(first, ledger) == ""
    resolved = (NOW + _dt.timedelta(hours=2)).isoformat(timespec="seconds")
    assert fix_ledger.waiting_on(first, ledger, resolved) == ""


def test_a_wait_holds_what_is_left_of_the_red_it_was_said_of_and_nothing_else(tmp_path):
    """da24a9f9: a fixer mended one of two tests and waited on a site for the other, and
    the one left was a new problem to the pass, so a second fixer went at the outage."""

    def sent_at(*ids: str, action: str = fix_plan.DISPATCH, **fields) -> fix_plan.Decision:
        return fix_plan.Decision(action, "n", (failure(signature=ids, **fields),))

    path = tmp_path / "dispatch.json"
    both = sent_at("t.py::a", "t.py::b")
    key = fix_ledger.decision_key(both)
    fix_ledger.record_sent(path, both, NOW)
    left = sent_at("t.py::b", sha="next")
    assert fix_ledger.waiting_on(left, fix_ledger.read_ledger(path)) == ""
    fix_ledger.mark_waiting(path, key, "u/1")
    ledger = fix_ledger.read_ledger(path)
    when = NOW.isoformat(timespec="seconds")
    assert fix_ledger.last_wait(left, ledger) == (when, "u/1")
    for other in (
        sent_at("t.py::b", "t.py::new"),
        sent_at("t.py::b", number=7),
        sent_at("t.py::b", project="tvshell"),
        sent_at("t.py::b", action=fix_plan.RESOLVE),
        sent_at(),
    ):
        assert fix_ledger.last_wait(other, ledger) == ("", ""), other
    resolved = (NOW + _dt.timedelta(hours=2)).isoformat(timespec="seconds")
    assert fix_ledger.waiting_on(left, ledger, resolved) == ""


def test_a_group_records_no_signature_of_its_own(tmp_path):
    group = fix_plan.Decision(fix_plan.UPSTREAM, "n", (failure(), failure(project="tvshell")))
    assert fix_ledger.sent_signature(group) == ()
    path = tmp_path / "dispatch.json"
    fix_ledger.record_sent(path, group, NOW, "dependabot")
    entry = fix_ledger.read_ledger(path)[fix_ledger.decision_key(group)]
    assert "signature" not in entry
    assert entry["problem"] == fix_ledger.problem_key(group)
    assert entry["source"] == "dependabot"


def test_never_sent_is_false_for_a_failure_sent_at_alone_or_in_a_group_under_any_action(tmp_path):
    mine, other = failure(), failure(project="tvshell")
    assert fix_ledger.never_sent(mine, {})
    for n, (action, members) in enumerate(
        (
            (fix_plan.DISPATCH, (mine,)),
            (fix_plan.RESOLVE, (mine,)),
            (fix_plan.UPSTREAM, (mine, other)),
        )
    ):
        path = tmp_path / f"{n}.json"
        fix_ledger.record_sent(path, fix_plan.Decision(action, "n", members), NOW)
        ledger = fix_ledger.read_ledger(path)
        assert not fix_ledger.never_sent(mine, ledger), action
        assert fix_ledger.never_sent(failure(project="pathswitch"), ledger), action


def test_never_sent_counts_neither_a_dead_session_nor_a_malformed_entry(tmp_path):
    path = tmp_path / "dispatch.json"
    decision = fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(),))
    key = fix_ledger.decision_key(decision)
    fix_ledger.record_sent(path, decision, NOW)
    assert fix_ledger.mark_dead(path, key, "it never started")
    assert fix_ledger.never_sent(failure(), fix_ledger.read_ledger(path))
    assert fix_ledger.never_sent(failure(), {key: "not an entry"})


def test_a_blocked_dispatch_is_remembered_with_its_reason_until_its_escalation_resolves(tmp_path):
    path = tmp_path / "dispatch.json"
    decision = fix_plan.Decision(fix_plan.DISPATCH, "n", (failure(),))
    key = fix_ledger.decision_key(decision)
    assert not fix_ledger.mark_blocked(path, key, "before any dispatch"), "nothing to mark yet"
    fix_ledger.record(path, key, "n", NOW)
    assert fix_ledger.blocked_reason(decision, fix_ledger.read_ledger(path)) == ""
    assert fix_ledger.mark_blocked(path, key, "the fixture needs a database the runner lacks")
    ledger = fix_ledger.read_ledger(path)
    assert (
        fix_ledger.blocked_reason(decision, ledger)
        == "the fixture needs a database the runner lacks"
    )
    assert fix_ledger.already_sent(decision, ledger, NOW + _dt.timedelta(days=30)) == NOW.isoformat(
        timespec="seconds"
    )
    assert not fix_ledger.mark_blocked(path, "unknown:key", "ignored")
    assert "unknown:key" not in fix_ledger.read_ledger(path), "a stamp no dispatch made is noise"


# --- the report -----------------------------------------------------------------------


def test_the_report_says_what_will_be_sent_what_was_held_and_what_is_skipped(tmp_path):
    sent = fix_plan.Decision(fix_plan.DISPATCH, "1 check failing: t", (failure(number=1),))
    fresh = fix_plan.Decision(fix_plan.UPSTREAM, "one vendored failure", (failure(number=2),))
    skipped = fix_plan.Decision(fix_plan.SKIP, "red by construction", (failure(number=3),))
    held = fix_plan.Decision(fix_plan.HOLD, "held: origin/main is red", (failure(number=4),))
    path = tmp_path / "dispatch.json"
    fix_ledger.record(path, fix_ledger.decision_key(sent), sent.note, NOW)
    text = fix_ledger.render([sent, fresh, skipped, held], fix_ledger.read_ledger(path))
    lines = text.splitlines()
    assert lines[0].startswith("sent     carameli #1 -- already dispatched at 2026-09-18")
    assert lines[1].startswith("upstream carameli #2 -- one vendored failure")
    assert lines[2].startswith("skip     carameli #3 -- red by construction")
    assert lines[3] == "held     carameli #4 -- held: origin/main is red"


def test_an_empty_plan_says_so():
    assert fix_ledger.render([], {}) == "nothing is red"
