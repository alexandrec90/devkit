"""`scripts/fix_verify.py`: a harness-ledger resolution is held to the fix it names."""

from __future__ import annotations

import datetime as _dt
import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import fix_verify
import harness_triage as triage

NOW = _dt.datetime(2026, 9, 26, 12, 0, tzinfo=_dt.UTC)


def resolution(pr: str, days_ago: float = 3, ref: str = "aaaabbbb") -> str:
    stamp = (NOW - _dt.timedelta(days=days_ago)).isoformat(timespec="seconds")
    return f"{stamp}\tevent=triage-resolved\tref={ref}\tpr={pr}\tnote=fixed"


def items(*lines: str) -> list[triage.Item]:
    return triage.read_items("\n".join(lines))


def test_the_pr_field_names_a_number_a_url_a_branch_or_nothing():
    assert fix_verify.target("#402") == ("devkit", "402")
    assert fix_verify.target("402") == ("devkit", "402")
    assert fix_verify.target("https://github.com/o/carameli/pull/12") == ("carameli", "12")
    assert fix_verify.target("agent/fix-harness-ledger-0919") == (
        "",
        "agent/fix-harness-ledger-0919",
    )
    assert fix_verify.target("-") == ("", "")
    assert fix_verify.target("see the note") == ("", "")


def test_a_claude_worktree_branch_is_a_branch_though_it_has_no_slash(tmp_path):
    """Supervision 2026-10-01: four groups resolved onto `worktree-proud-greeting-pinwheel`
    were never in flight -- the branch pattern wanted a slash -- so the next reap-stale row
    sent a fixer that rewrote the supervisor's fix as #488, and a branch that never merged
    would have left them retired for good. 17 resolutions on the ledger named one."""
    assert fix_verify.target("worktree-proud-greeting-pinwheel") == (
        "",
        "worktree-proud-greeting-pinwheel",
    )
    assert fix_verify.target("worktree-shimmying-nibbling-bee-2")[1]
    assert fix_verify.target("-") == ("", ""), "still the no-fix verdict"
    lines = items(resolution("worktree-proud-greeting-pinwheel", ref="33333333"))
    assert fix_verify.in_flight(lines, tmp_path / "v.json", NOW) == {
        "33333333": "worktree-proud-greeting-pinwheel"
    }


def at(hours_ago: float) -> str:
    return (NOW - _dt.timedelta(hours=hours_ago)).isoformat(timespec="seconds")


MERGED = fix_verify.Pr(fix_verify.LANDED)
OPEN = fix_verify.Pr(fix_verify.OPEN)
CLOSED = fix_verify.Pr(fix_verify.CLOSED)


def finding(hours_ago: float, detail: str = "installer-failed: an installer failed") -> str:
    return f"{at(hours_ago)}\tevent=fix-pass-finding\tproject=devkit\tdetail={detail}"


def test_a_merged_fix_stands_and_is_never_asked_about_again(tmp_path):
    asked = []
    lookup = lambda where, what: asked.append(what) or [MERGED]
    cache = tmp_path / "v.json"
    assert fix_verify.verify(items(resolution("agent/x")), lookup, cache, NOW).reopen == []
    assert fix_verify.verify(items(resolution("agent/x")), lookup, cache, NOW).reopen == []
    assert asked == ["agent/x"]


def test_a_fix_closed_unmerged_is_reopened(tmp_path):
    [(ref, why)] = fix_verify.verify(
        items(resolution("#7")), lambda *_: [CLOSED], tmp_path / "v.json", NOW
    ).reopen
    assert ref == "aaaabbbb" and "closed without merging" in why


def test_a_branch_no_pr_ever_came_from_is_reopened_after_the_grace_only(tmp_path):
    cache = tmp_path / "v.json"
    none = lambda *_: []
    fresh = fix_verify.verify(items(resolution("agent/x", days_ago=1)), none, cache, NOW)
    assert fresh.reopen == []
    [(_, why)] = fix_verify.verify(
        items(resolution("agent/x", days_ago=3)), none, cache, NOW
    ).reopen
    assert why.startswith("no PR from agent/x opened or merged after this resolution")


def test_an_open_pr_is_in_flight_and_left_alone(tmp_path):
    outcome = fix_verify.verify(
        items(resolution("agent/x", 10)), lambda *_: [OPEN], tmp_path / "v", NOW
    )
    assert outcome == fix_verify.Outcome()


def test_a_fix_that_has_not_landed_is_in_flight_until_verify_settles_it(tmp_path):
    """d677ea57's other half: what `harness_triage.pending_groups` needs -- every standing
    recent resolution naming a PR or branch that `verify` has not cached as merged."""
    cache = tmp_path / "v.json"
    lines = items(resolution("410", ref="11111111"), resolution("-", ref="22222222"))
    assert fix_verify.in_flight(lines, cache, NOW) == {"11111111": "410"}
    fix_verify.verify(lines, lambda *_: [MERGED], cache, NOW)
    assert fix_verify.in_flight(lines, cache, NOW) == {}


def test_rows_filed_while_the_fix_was_in_flight_retire_when_it_merges(tmp_path):
    """7a94f5bc: a row filed after the resolution but before its PR merged was held as
    pending, then read as `RECURRED` the moment the merge settled it -- a session sent to
    re-prove #434 hours after it had fixed the defect. Only a row after the merge is one."""
    first, waiting, after = finding(10), finding(5), finding(1)
    head = triage.item_id(first)
    lines = items(first, resolution("agent/x", days_ago=8 / 24, ref=head), waiting, after)
    merge = fix_verify.Pr(fix_verify.LANDED, at(3), "https://github.com/o/devkit/pull/434")
    cache = tmp_path / "v.json"
    outcome = fix_verify.verify(lines, lambda *_: [merge], cache, NOW)
    [(row, note, pr)] = outcome.covered
    assert row == triage.item_id(waiting), "the row after the merge is a real recurrence"
    assert pr == merge.url and f"[{head}]" in note and at(3) in note
    assert row in triage.load_settled(cache), "merged by construction: never in flight"


def test_a_resolution_carried_to_a_new_branch_covers_from_when_it_was_first_made(tmp_path):
    """#456 merged at 02:34, a minute after data-lake filed the group again at 02:33;
    the resolution naming it was written at 02:06 and re-pointed after the carry. Measured
    from the re-point, that row read as a fix that did not hold."""
    first, waiting = finding(10), finding(6)
    head = triage.item_id(first)
    carried = (
        f"{at(4)}\tevent=triage-resolved\tref={head}\tpr=agent/x-2\tnote=fixed\tresolved={at(8)}"
    )
    lines = items(first, resolution("agent/x", days_ago=8 / 24, ref=head), waiting, carried)
    merge = fix_verify.Pr(fix_verify.LANDED, at(2), "https://github.com/o/devkit/pull/456")
    asked = []
    outcome = fix_verify.verify(
        lines, lambda _, what: asked.append(what) or [merge], tmp_path / "v", NOW
    )
    assert asked == ["agent/x-2"]
    assert [row for row, _, _ in outcome.covered] == [triage.item_id(waiting)]


def test_a_run_begun_before_the_merge_is_covered_though_filed_after_it(tmp_path):
    """1fad5675: social-scraper #68 merged at 04:04Z, four minutes into a scrape that failed
    on the old code at 04:13Z. Filed after the merge, it read as the fix not holding, and
    the pass sent a session to re-prove it. Its `started=` says which code it ran."""
    first = finding(10)
    head = triage.item_id(first)
    spanning = f"{finding(1)}\tstarted={at(3.5)}"
    later = f"{finding(1 / 2)}\tstarted={at(2)}"
    lines = items(first, resolution("agent/x", days_ago=8 / 24, ref=head), spanning, later)
    merge = fix_verify.Pr(fix_verify.LANDED, at(3), "https://github.com/o/s/pull/68")
    [(row, note, _)] = fix_verify.verify(lines, lambda *_: [merge], tmp_path / "v", NOW).covered
    assert row == triage.item_id(spanning), "a run begun after the merge is a recurrence"
    assert "after this row's run began" in note


def test_a_run_from_a_checkout_without_the_merge_is_covered_though_begun_after_it(tmp_path):
    """d7b9c8c4: devkit #659 merged at 05:10Z; the Worktree Reconcile begun at 05:15Z ran
    from a devkit checkout two commits behind it and failed as #659 had stopped it
    failing. Its `head_at=` says the code predates the merge -- for devkit's merge only."""
    first = finding(10)
    head = triage.item_id(first)
    behind = f"{finding(1)}\tstarted={at(2.5)}\thead_at={at(6)}"
    pulled = f"{finding(1 / 2)}\tstarted={at(2)}\thead_at={at(3)}"
    lines = items(first, resolution("agent/x", days_ago=8 / 24, ref=head), behind, pulled)
    merge = fix_verify.Pr(fix_verify.LANDED, at(3), "https://github.com/o/devkit/pull/659")
    [(row, _, _)] = fix_verify.verify(lines, lambda *_: [merge], tmp_path / "a", NOW).covered
    assert row == triage.item_id(behind), "a checkout at the merge commit has the fix"
    elsewhere = fix_verify.Pr(fix_verify.LANDED, at(3), "https://github.com/o/carameli/pull/9")
    assert fix_verify.verify(lines, lambda *_: [elsewhere], tmp_path / "b", NOW).covered == []
    assert fix_verify.ran_from(lines[2]) == _dt.datetime.fromisoformat(at(2.5)), "no repo"
    assert fix_verify.ran_from(lines[2], "carameli") == _dt.datetime.fromisoformat(at(2.5))
    assert fix_verify.ran_from(lines[2], "devkit") == _dt.datetime.fromisoformat(at(6))
    unreadable = items(f"{finding(1)}\tstarted={at(2.5)}\thead_at=never")[0]
    assert fix_verify.ran_from(unreadable, "devkit") == _dt.datetime.fromisoformat(at(2.5))


def test_a_finding_about_a_project_is_dated_by_the_checkout_that_filed_it(tmp_path):
    """f97bc2fd: devkit #801 merged at 14:37Z and stopped a stall being filed; the pass at
    15:04Z still ran `origin/green`, two commits behind, and filed it again against
    tvshell. The row's project is tvshell's, but the code that judged it is devkit's
    (`filer=`), so devkit's merge is measured against that checkout's `head_at=`."""
    stall = "stalled: waiting since 2026-11-22T14:00: tvshell origin/main (local e2e)"
    row = lambda hours: finding(hours, stall).replace("project=devkit", "project=tvshell")
    first = row(10)
    behind = f"{row(1)}\tfiler=devkit\thead_at={at(20)}"
    current = f"{row(1 / 2)}\tfiler=devkit\thead_at={at(3)}"
    unsaid = f"{row(1 / 4)}\thead_at={at(20)}"
    lines = items(
        first,
        resolution("agent/x", days_ago=8 / 24, ref=triage.item_id(first)),
        behind,
        current,
        unsaid,
    )
    merge = fix_verify.Pr(fix_verify.LANDED, at(3), "https://github.com/o/devkit/pull/801")
    [(row_id, _, _)] = fix_verify.verify(lines, lambda *_: [merge], tmp_path / "a", NOW).covered
    assert row_id == triage.item_id(behind), "only the row a checkout behind the merge filed"
    assert fix_verify.ran_from(lines[2], "devkit") == _dt.datetime.fromisoformat(at(20))
    assert fix_verify.ran_from(lines[2], "tvshell") == _dt.datetime.fromisoformat(at(1)), (
        "tvshell's own merge is not what that checkout was behind"
    )
    elsewhere = fix_verify.Pr(fix_verify.LANDED, at(3), "https://github.com/o/carameli/pull/9")
    assert fix_verify.verify(lines, lambda *_: [elsewhere], tmp_path / "b", NOW).covered == []


def test_a_row_stale_code_files_after_its_fix_settled_is_covered_too(tmp_path):
    """42348504: #812's resolution was settled when the next pass, still running the release
    before it, filed the group again, and it read as a fix that did not hold."""
    first = finding(10)
    head = triage.item_id(first)
    fixed = resolution("agent/x", days_ago=8 / 24, ref=head)
    merge = fix_verify.Pr(fix_verify.LANDED, at(3), "https://github.com/o/devkit/pull/812")
    cache, asked = tmp_path / "v", []

    def lookup(*named):
        asked.append(named)
        return [merge]

    fix_verify.verify(items(first, fixed), lookup, cache, NOW)
    asked.clear()
    assert fix_verify.verify(items(first, fixed), lookup, cache, NOW).covered == []
    assert asked == [], "settled, and nothing filed since: GitHub is not asked again"

    again = resolution("812", days_ago=2.5 / 24, ref=triage.item_id(finding(9)))
    stale = f"{finding(1)}\tfiler=devkit\thead_at={at(20)}"
    current = f"{finding(1 / 2)}\tfiler=devkit\thead_at={at(3)}"
    lines = items(first, finding(9), fixed, again, stale, current)
    covered = fix_verify.verify(lines, lookup, cache, NOW).covered
    assert [row for row, _, _ in covered] == [triage.item_id(stale)], "once, and not the new one"


def test_an_unreadable_start_falls_back_to_when_the_row_was_filed(tmp_path):
    first = finding(10)
    garbled = f"{finding(1)}\tstarted=not a time"
    lines = items(first, resolution("agent/x", days_ago=8 / 24, ref=triage.item_id(first)))
    lines += items(garbled)
    merge = fix_verify.Pr(fix_verify.LANDED, at(3))
    assert fix_verify.ran_from(lines[-1]) == _dt.datetime.fromisoformat(at(1))
    assert fix_verify.verify(lines, lambda *_: [merge], tmp_path / "v", NOW).covered == []


def test_nothing_is_covered_without_a_readable_merge_time_or_by_another_group(tmp_path):
    first, waiting = finding(10), finding(5)
    other = finding(5, detail="something else entirely")
    lines = items(first, resolution("agent/x", days_ago=8 / 24, ref=triage.item_id(first)))
    lines += items(waiting, other)
    assert fix_verify.verify(lines, lambda *_: [MERGED], tmp_path / "a", NOW).covered == []
    merge = fix_verify.Pr(fix_verify.LANDED, at(1))
    covered = fix_verify.verify(lines, lambda *_: [merge], tmp_path / "b", NOW).covered
    assert [row for row, _, _ in covered] == [triage.item_id(waiting)]
    assert covered[0][2] == "agent/x", "no url: the resolution's own pr= stands in"


def test_a_reused_branch_name_does_not_settle_a_fix_written_after_its_old_pr_merged(tmp_path):
    """The pass cuts `agent/fix-harness-ledger-0927` again after #427 merged from it, so
    `gh pr list --head` answers #427 for a resolution written a day later -- which then
    settled on the spot, before the fix it names had a PR at all."""
    old = fix_verify.Pr(fix_verify.LANDED, at(40), "https://github.com/o/devkit/pull/427")
    lines = items(resolution("agent/fix-harness-ledger-0927", days_ago=1 / 24))
    cache = tmp_path / "v.json"
    assert fix_verify.verify(lines, lambda *_: [old], cache, NOW) == fix_verify.Outcome()
    assert fix_verify.in_flight(lines, cache, NOW) == {"aaaabbbb": "agent/fix-harness-ledger-0927"}
    new = fix_verify.Pr(fix_verify.LANDED, at(0), "https://github.com/o/devkit/pull/440")
    fix_verify.verify(lines, lambda *_: [old, new], cache, NOW)
    assert fix_verify.in_flight(lines, cache, NOW) == {}


def test_a_number_names_one_pr_even_one_merged_before_the_resolution(tmp_path):
    lines = items(resolution("#430", days_ago=1 / 24))
    earlier = fix_verify.Pr(fix_verify.LANDED, at(40))
    fix_verify.verify(lines, lambda *_: [earlier], tmp_path / "v.json", NOW)
    assert fix_verify.in_flight(lines, tmp_path / "v.json", NOW) == {}


def test_relevant_drops_only_a_branchs_merges_from_before_the_resolution():
    branch = fix_verify.Resolution("r", at(10), "agent/x", "n")
    number = fix_verify.Resolution("r", at(10), "#427", "n")
    stale = fix_verify.Pr(fix_verify.LANDED, at(20))
    fresh = fix_verify.Pr(fix_verify.LANDED, at(1))
    unknown = fix_verify.Pr(fix_verify.LANDED, "")
    assert fix_verify.relevant(branch, [stale, fresh, unknown, OPEN]) == [fresh, unknown, OPEN]
    assert fix_verify.relevant(number, [stale, fresh]) == [stale, fresh]


def test_the_first_merge_after_the_resolution_is_when_the_fix_landed():
    written = fix_verify.Resolution("r", at(10), "agent/x", "n")
    stale = fix_verify.Pr(fix_verify.LANDED, at(20))
    first = fix_verify.Pr(fix_verify.LANDED, "2026-09-26T06:00:00Z")
    later = fix_verify.Pr(fix_verify.LANDED, at(1))
    assert fix_verify.landed(written, [later, stale, first, OPEN]) == first
    assert fix_verify.landed(written, [stale, fix_verify.Pr(fix_verify.LANDED, "junk")]) is None


def test_only_standing_recent_resolutions_that_name_something_are_checked():
    old = resolution("agent/x", days_ago=30, ref="11111111")
    blank = resolution("-", ref="22222222")
    undone = resolution("agent/y", ref="33333333")
    stamp = NOW.isoformat(timespec="seconds")
    reopened = f"{stamp}\tevent=triage-reopened\tref=33333333\tnote=x"
    assert fix_verify.recent(items(old, blank, undone, reopened), NOW) == []


REST_MERGED = {"state": "closed", "merged_at": "2026-09-26T06:00:00Z", "html_url": "u/402"}
REST_CLOSED = {"state": "closed", "merged_at": None, "html_url": ""}


def test_the_lookup_asks_gh_by_number_in_one_project_and_by_branch_in_all(tmp_path):
    for name in ("devkit", "carameli"):
        (tmp_path / name).mkdir()
    calls = []

    def gh_for(project_dir):
        def gh(*args):
            calls.append((project_dir.name, args))
            payload = REST_MERGED if args[1].endswith("/402") else [REST_CLOSED]
            return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")

        return gh

    lookup = fix_verify.gh_lookup(tmp_path, ["devkit", "carameli", "gone"], gh_for)
    assert lookup("devkit", "402") == [fix_verify.Pr("MERGED", "2026-09-26T06:00:00Z", "u/402")]
    assert lookup("", "agent/x") == [CLOSED, CLOSED]
    by_branch = "repos/{owner}/{repo}/pulls?head={owner}:agent/x&state=all&per_page=100"
    assert calls == [
        ("devkit", ("api", "repos/{owner}/{repo}/pulls/402")),
        ("devkit", ("api", by_branch)),
        ("carameli", ("api", by_branch)),
    ]


def test_the_lookup_asks_rest_not_graphql_and_reads_a_merge_off_merged_at():
    """f28b2d0d: `gh pr view`/`gh pr list` are GraphQL, whose quota the pass's own
    lookups spent (2026-12-19); REST answered every PR they were refused."""
    assert fix_verify.rest_endpoint("7", ("--repo", "o/tvshell")) == "repos/o/tvshell/pulls/7"
    assert fix_verify.rest_endpoint("agent/a b", ("--repo", "o/tv")) == (
        "repos/o/tv/pulls?head=o:agent/a%20b&state=all&per_page=100"
    )
    assert fix_verify._from_rest(REST_MERGED).state == fix_verify.LANDED
    assert fix_verify._from_rest(REST_CLOSED) == CLOSED
    assert fix_verify._from_rest({"state": "open"}).state == fix_verify.OPEN


def test_a_project_with_no_checkout_here_is_asked_by_repo(tmp_path):
    """9b7c0a3c, ad134cbd: desktop-b9fc8vp carries no tvshell, so it never asked about
    the branch whose PR (#109) merged the fix, and reopened both groups two days on."""
    (tmp_path / "devkit").mkdir()
    calls = []

    def gh_for(where):
        def gh(*args):
            calls.append((where.name, args))
            if args[0] == "api":
                rest = {"state": "closed", "merged_at": "2026-09-26T06:00:00Z", "html_url": "u/109"}
                payload = rest if args[1].endswith("/109") else [rest]
            else:
                payload = [{"state": "MERGED", "mergedAt": "2026-09-26T06:00:00Z", "url": "u/109"}]
            return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")

        return gh

    remote = {"tvshell": "o/tvshell"}
    lookup = fix_verify.gh_lookup(tmp_path, ["devkit"], gh_for, remote)
    pr = fix_verify.Pr("MERGED", "2026-09-26T06:00:00Z", "u/109")
    assert lookup("", "agent/mark") == [pr, pr]
    assert lookup("tvshell", "109") == [pr]
    assert lookup("gone", "1") == [], "neither carried nor known: nothing asked"
    fields = ("--json", "state,mergedAt,url")
    query = "head={owner}:agent/mark&state=all&per_page=100"
    assert calls == [
        ("devkit", ("api", "repos/{owner}/{repo}/pulls?" + query)),
        (tmp_path.name, ("api", "repos/o/tvshell/pulls?" + query.replace("{owner}", "o"))),
        (tmp_path.name, ("api", "repos/o/tvshell/pulls/109")),
    ]
    calls.clear()
    mentions = fix_verify.gh_mentions(tmp_path, ["devkit"], gh_for, remote)
    assert mentions("9b7c0a3c") == [pr, pr]
    search = ("pr", "list", "--state", "merged", "--search", "9b7c0a3c")
    assert calls == [
        ("devkit", (*search, *fields)),
        (tmp_path.name, (*search, "--repo", "o/tvshell", *fields)),
    ]


def test_elsewhere_names_each_uncarried_project_under_devkits_owner(tmp_path, monkeypatch):
    devkit = tmp_path / "devkit"
    (devkit / ".git").mkdir(parents=True)
    monkeypatch.setattr(triage, "not_carried", lambda base: {"tvshell", "netlog"})
    assert fix_verify.elsewhere(devkit) == {}, "no readable origin: nothing more is asked"
    (devkit / ".git" / "config").write_text(
        '[remote "origin"]\n\turl = https://github.com/o/devkit.git\n', encoding="utf-8"
    )
    assert fix_verify.elsewhere(devkit) == {"netlog": "o/netlog", "tvshell": "o/tvshell"}


def test_a_signed_out_gh_is_unanswered_and_a_missing_pr_answers_nothing(tmp_path):
    (tmp_path / "devkit").mkdir()
    for said in ("HTTP 401: Bad credentials", "To get started with GitHub CLI, run: gh auth login"):
        failing = lambda _d, said=said: lambda *a: subprocess.CompletedProcess(a, 1, "", said)
        with pytest.raises(fix_verify.Unanswered):
            fix_verify.gh_lookup(tmp_path, ["devkit"], failing)("devkit", "1")
    missing = "gh: Not Found (HTTP 404)"
    gone = lambda _d: lambda *a: subprocess.CompletedProcess(a, 1, "", missing)
    assert fix_verify.gh_lookup(tmp_path, ["devkit"], gone)("devkit", "1") == []


def test_a_pass_past_its_deadline_reopens_nothing(tmp_path):
    """alex-pc, 2026-12-19 01:04Z: the pass had run past its deadline, so `run_bounded`
    started no `gh` call, and each empty answer read as "no PR from it" -- 186
    resolutions reopened in one second, social-scraper #184 and devkit #1001 among them,
    every one merged. A lookup GitHub never answered leaves the resolution for the next
    pass: neither reopened nor settled."""
    (tmp_path / "devkit").mkdir()
    said = "not started: past the caller's deadline"
    refused = lambda _d: (
        lambda *a: subprocess.CompletedProcess(a, fix_verify.sweep.TIMED_OUT, "", said)
    )
    outage = lambda _d: lambda *a: subprocess.CompletedProcess(a, 1, "", "HTTP 502: Bad Gateway")
    lines = items(
        resolution("https://github.com/o/devkit/pull/1001", ref="11111111"),
        resolution("agent/fix-harness-ledger-1211-6", ref="22222222"),
    )
    cache = tmp_path / "v.json"
    for gh_for in (refused, outage):
        lookup = fix_verify.gh_lookup(tmp_path, ["devkit"], gh_for)
        mentions = fix_verify.gh_mentions(tmp_path, ["devkit"], gh_for)
        assert fix_verify.verify(lines, lookup, cache, NOW, mentions) == fix_verify.Outcome()
    assert json.loads(cache.read_text(encoding="utf-8")) == [], "nothing settled"
    assert fix_verify.in_flight(lines, cache, NOW) == {
        "11111111": "https://github.com/o/devkit/pull/1001",
        "22222222": "agent/fix-harness-ledger-1211-6",
    }, "still in flight, so the next pass asks again"
    # The same branch after GitHub answers that no PR ever came from it: reopened.
    answered = lambda _d: lambda *a: subprocess.CompletedProcess(a, 0, "[]", "")
    lookup = fix_verify.gh_lookup(tmp_path, ["devkit"], answered)
    [(ref, _)] = fix_verify.verify(lines[1:], lookup, cache, NOW).reopen
    assert ref == "22222222"


def test_unanswered_is_a_failed_ask_never_an_answer():
    run = lambda code, err: subprocess.CompletedProcess([], code, "", err)
    assert fix_verify.unanswered(run(fix_verify.sweep.TIMED_OUT, "not started"))
    assert fix_verify.unanswered(run(1, "HTTP 503: Service Unavailable"))
    assert fix_verify.unanswered(run(4, "gh auth login"))
    assert not fix_verify.unanswered(run(0, ""))
    assert not fix_verify.unanswered(run(1, "Could not resolve to a PullRequest"))
    assert not fix_verify.unanswered(run(1, "gh: Not Found (HTTP 404)"))


def test_a_gh_that_cannot_answer_is_unanswered_not_empty(tmp_path):
    """2026-12-19 01:04Z: alex-pc's first dispatch pass, with no settled cache, asked
    GitHub about every resolution while github.com timed out, read each failure as "no
    PR", and reopened 186 resolutions whose fixes (#986, #997, #1002) had merged."""
    (tmp_path / "devkit").mkdir()
    failing = lambda _d: lambda *a: subprocess.CompletedProcess(a, 1, "", "HTTP 401")
    garbled = lambda _d: lambda *a: subprocess.CompletedProcess(a, 0, "<html>", "")
    for gh_for in (failing, garbled):
        for ask in (
            lambda g=gh_for: fix_verify.gh_lookup(tmp_path, ["devkit"], g)("devkit", "1"),
            lambda g=gh_for: fix_verify.gh_lookup(tmp_path, ["devkit"], g)("", "agent/x"),
            lambda g=gh_for: fix_verify.gh_mentions(tmp_path, ["devkit"], g)("aaaabbbb"),
        ):
            try:
                ask()
            except fix_verify.Unanswered:
                continue
            raise AssertionError("a failed gh call read as an empty answer")


def test_one_repo_failing_does_not_hide_a_merge_another_answered(tmp_path):
    for name in ("devkit", "carameli"):
        (tmp_path / name).mkdir()
    merged = {"state": "closed", "merged_at": "2026-09-26T06:00:00Z", "html_url": "u/1"}
    closed = {"state": "closed", "merged_at": None, "html_url": "u/2"}

    def gh_for(found):
        def gh_for_dir(where):
            def gh(*args):
                if where.name == "carameli":
                    return subprocess.CompletedProcess(args, 1, "", "timed out")
                return subprocess.CompletedProcess(args, 0, json.dumps([found]), "")

            return gh

        return gh_for_dir

    lookup = fix_verify.gh_lookup(tmp_path, ["devkit", "carameli"], gh_for(merged))
    assert lookup("", "agent/x") == [fix_verify.Pr("MERGED", "2026-09-26T06:00:00Z", "u/1")]
    closed_only = fix_verify.gh_lookup(tmp_path, ["devkit", "carameli"], gh_for(closed))
    try:
        closed_only("", "agent/x")
    except fix_verify.Unanswered:
        return
    raise AssertionError("a closed PR is no verdict while another repo went unasked")


def test_an_unanswered_lookup_or_search_reopens_nothing_and_asks_again(tmp_path):
    asked = []

    def unanswered(*args):
        asked.append(args)
        raise fix_verify.Unanswered

    cache = tmp_path / "v.json"
    old = items(resolution("agent/x", days_ago=3))
    two = old + items(resolution("agent/y", days_ago=3, ref="ccccdddd"))
    assert fix_verify.verify(two, unanswered, cache, NOW) == fix_verify.Outcome()
    assert len(asked) == 1, "a rate-limited pass spends nothing more on the rest"
    assert triage.load_settled(cache) == set(), "not settled: asked again next pass"
    closed = items(resolution("#7"))
    outcome = fix_verify.verify(closed, lambda *_: [CLOSED], cache, NOW, unanswered)
    assert outcome.reopen == [], "the search that might find the fix did not answer"
    none = lambda *_: []
    outcome = fix_verify.verify(old, none, cache, NOW, unanswered)
    assert outcome.reopen == []
    [(_, why)] = fix_verify.verify(old, none, cache, NOW, lambda _ref: []).reopen
    assert why.startswith("no PR from agent/x"), "an answered silence still reopens"


def test_a_merged_pr_naming_the_group_settles_a_branch_that_never_landed(tmp_path):
    """950c4a96: the resolution named `agent/fix-harness-ledger-0927-3`, whose only PR
    (#429) merged that morning; the fix went out from `-0927-19` as #440, whose body names
    the group. Reopening it sent a fixer to find #440 by hand."""
    first, waiting = finding(80), finding(60)
    head = triage.item_id(first)
    lines = items(first, resolution("agent/fix-harness-ledger-0927-3", days_ago=3, ref=head))
    lines += items(waiting)
    old = fix_verify.Pr(fix_verify.LANDED, at(90), "https://github.com/o/devkit/pull/429")
    fix = fix_verify.Pr(fix_verify.LANDED, at(50), "https://github.com/o/devkit/pull/440")
    asked = []
    mentions = lambda ref: asked.append(ref) or [fix]
    cache = tmp_path / "v.json"
    outcome = fix_verify.verify(lines, lambda *_: [old], cache, NOW, mentions)
    assert asked == [head] and outcome.reopen == []
    [(was, pr)] = outcome.found
    assert (was.ref, was.pr, pr) == (head, "agent/fix-harness-ledger-0927-3", fix)
    assert [row for row, _, url in outcome.covered] == [triage.item_id(waiting)]
    assert outcome.covered[0][2] == fix.url, "retired against the PR that held the fix"
    assert head in triage.load_settled(cache)


def test_a_pr_naming_the_group_that_merged_before_the_resolution_does_not_settle_it(tmp_path):
    earlier = fix_verify.Pr(fix_verify.LANDED, at(90), "u/12")
    outcome = fix_verify.verify(
        items(resolution("agent/x", days_ago=3)),
        lambda *_: [],
        tmp_path / "v",
        NOW,
        lambda _ref: [earlier, CLOSED, OPEN],
    )
    assert [ref for ref, _ in outcome.reopen] == ["aaaabbbb"] and outcome.found == []


def test_mentions_are_asked_only_of_a_resolution_about_to_be_reopened(tmp_path):
    asked = []
    mentions = lambda ref: asked.append(ref) or []
    for prs, days in (([OPEN], 3), ([], 1), ([MERGED], 3)):
        fix_verify.verify(
            items(resolution("agent/x", days_ago=days)),
            lambda *_, p=prs: p,
            tmp_path / f"v{days}{len(prs)}",
            NOW,
            mentions,
        )
    assert asked == []
    fix_verify.verify(items(resolution("#7")), lambda *_: [CLOSED], tmp_path / "c", NOW, mentions)
    assert asked == ["aaaabbbb"], "closed unmerged: the fix may have gone out elsewhere"


def test_named_by_is_the_first_merge_since_the_resolution():
    written = fix_verify.Resolution("r", at(10), "agent/x", "n")
    first, later = fix_verify.Pr(fix_verify.LANDED, at(8)), fix_verify.Pr(fix_verify.LANDED, at(2))
    stale, junk = fix_verify.Pr(fix_verify.LANDED, at(20)), fix_verify.Pr(fix_verify.LANDED, "?")
    assert fix_verify.named_by(written, [later, stale, junk, OPEN, first]) == first
    assert fix_verify.named_by(written, [stale, junk, CLOSED]) is None
    unreadable = fix_verify.Resolution("r", "junk", "agent/x", "n")
    assert fix_verify.named_by(unreadable, [first]) is None


def test_the_mentions_search_asks_every_project_for_merged_prs_naming_the_id(tmp_path):
    for name in ("devkit", "carameli"):
        (tmp_path / name).mkdir()
    calls = []

    def gh_for(project_dir):
        def gh(*args):
            calls.append((project_dir.name, args))
            row = {"state": "MERGED", "mergedAt": "2026-09-26T06:00:00Z", "url": "u/440"}
            code = 0 if project_dir.name == "devkit" else 1
            return subprocess.CompletedProcess(args, code, json.dumps([row, "junk"]), "")

        return gh

    mentions = fix_verify.gh_mentions(tmp_path, ["devkit", "carameli", "gone"], gh_for)
    assert mentions("950c4a96") == [fix_verify.Pr("MERGED", "2026-09-26T06:00:00Z", "u/440")]
    search = (
        "pr",
        "list",
        "--state",
        "merged",
        "--search",
        "950c4a96",
        "--json",
        "state,mergedAt,url",
    )
    assert calls == [("devkit", search), ("carameli", search)]


def test_judge_is_landed_open_closed_or_unlanded():
    fresh = fix_verify.Resolution("r", (NOW - _dt.timedelta(hours=1)).isoformat(), "agent/x", "n")
    old = fix_verify.Resolution("r", (NOW - _dt.timedelta(days=3)).isoformat(), "agent/x", "n")
    assert fix_verify.judge(fresh, [CLOSED, MERGED], NOW) == fix_verify.LANDED
    assert fix_verify.judge(old, [OPEN], NOW) == ""
    assert "closed without merging" in fix_verify.judge(fresh, [CLOSED], NOW)
    assert fix_verify.judge(fresh, [], NOW) == ""
    assert fix_verify.judge(old, [], NOW).startswith("no PR from agent/x")
