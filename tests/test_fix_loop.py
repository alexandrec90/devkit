"""`scripts/fix_loop.py`: every read-back turns a "no" into a finding, and plan writes nothing."""

from __future__ import annotations

import dataclasses
import datetime as _dt
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import fix_cycle
import fix_findings
import fix_ledger
import fix_loop
import fix_reports
import harness_triage as triage

NOW = _dt.datetime(2026, 9, 26, 12, 0, tzinfo=_dt.UTC)
KEY = "pr:carameli:412:abc:d:dispatch"
UPSTREAM_KEY = "upstream:2:deadbeef"
REAL_DEVKIT_FIXES = fix_loop.devkit_fixes  # `ctx` stubs it for every other test
REAL_VERIFY = fix_loop.fix_verify.verify  # and this


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    (tmp_path / "devkit").mkdir()
    monkeypatch.setattr(fix_reports, "CLAUDE_PROJECTS", tmp_path / "projects")
    monkeypatch.setattr(fix_loop.session_friction, "harvest", lambda *a, **k: [])
    # The machine's own Task Scheduler, which `close` would otherwise read and file.
    monkeypatch.setattr(fix_loop.schedule_health, "query", lambda *a, **k: [])
    # Nor the machine's own boot clock, which excuses a catch-up's overlap.
    monkeypatch.setattr(fix_loop.schedule_health, "awake_local", lambda now=None: None)
    # Nor the jobs its operator stood down: a PC with `devkit-worktree-reconcile` off
    # read the disabled-job tests' own job as deliberate and filed nothing.
    monkeypatch.setattr(fix_loop.schedule_health, "stood_down", lambda *a, **k: frozenset())
    monkeypatch.setattr(fix_loop.schedule_health, "stood_down_overdue", lambda *a, **k: {})
    # Nor any hand-made task of the machine's that no project claims.
    monkeypatch.setattr(fix_loop.project_tasks, "unowned_on_machine", lambda *a, **k: [])
    # Nor has it any task asked about by name.
    monkeypatch.setattr(
        fix_loop.collector_tasks,
        "run_argv",
        lambda argv: subprocess.CompletedProcess(argv, 1, "", "ERROR: no such task"),
    )
    # And its collectors: this machine's assignment, and a `docker ps` to judge it by.
    monkeypatch.setattr(fix_loop.collectors, "scheduled_tasks", lambda *a, **k: {})
    monkeypatch.setattr(fix_loop.collectors, "status_rows", lambda *a, **k: [])
    monkeypatch.setattr(
        fix_loop.fix_verify, "verify", lambda *a, **k: fix_loop.fix_verify.Outcome()
    )
    monkeypatch.setattr(
        fix_loop.bg_sessions, "stop_finished", lambda trees, runner: [f"x in {t}" for t in trees]
    )
    monkeypatch.setattr(fix_loop, "session_listing", list)
    monkeypatch.setattr(fix_loop.friction_pending, "detector_fixes", lambda gh, git: [])
    monkeypatch.setattr(fix_loop, "devkit_fixes", lambda ctx: ())  # GitHub's devkit PRs
    # And every project's open PRs and default-branch runs, which the tripwires read.
    monkeypatch.setattr(
        fix_loop.fix_tripwires, "tripped", lambda *a, **k: fix_loop.fix_tripwires.Trips()
    )
    return fix_loop.Context(
        tmp_path,
        ["devkit", "carameli"],
        tmp_path / "devkit",
        tmp_path / ".worktrees" / "dispatch.json",
        tmp_path / "history.jsonl",
        fix_cycle.DISPATCH,
        NOW,
    )


def tree(
    ctx,
    monkeypatch,
    *,
    key=KEY,
    sent=NOW,
    blocked="",
    friction="",
    transcript_age=None,
    branch="agent/x-0919",
):
    """One stamped fixer tree, as `read_trees` would return it."""
    path = ctx.root / "carameli" / ".claude" / "worktrees" / "x"
    (path / "logs").mkdir(parents=True, exist_ok=True)
    fix_reports.stamp(path, key, "n", sent, problem="problem-1")
    if blocked:
        (path / fix_reports.BLOCKED_FILE).write_text(blocked, encoding="utf-8")
    if friction:
        (path / fix_reports.FRICTION_FILE).write_text(friction, encoding="utf-8")
    if transcript_age is not None:
        log = fix_reports.transcript_dir(path) / "s.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(
            f'{{"timestamp": "{(NOW - transcript_age).isoformat()}"}}\n', encoding="utf-8"
        )
        stamp = (NOW - transcript_age).timestamp()
        os.utime(log, (stamp, stamp))
    one = fix_reports.Tree(
        "carameli",
        path,
        branch,
        fix_reports.read_stamp(path),
        fix_reports.friction_lines(path),
    )
    monkeypatch.setattr(fix_loop.fix_reports, "read_trees", lambda root, projects: [one])
    return path


def close(ctx) -> tuple[fix_loop.Closed, fix_findings.Journal]:
    journal = fix_findings.Journal(ctx.devkit_dir)
    return fix_loop.close(ctx, journal), journal


def kinds(journal) -> list[str]:
    return sorted(f.kind for f in journal.findings)


def test_a_blocked_report_is_marked_filed_with_its_problem_and_read_once(ctx, monkeypatch):
    fix_ledger.record(ctx.ledger_path, KEY, "n", NOW)
    path = tree(ctx, monkeypatch, blocked="needs a database", transcript_age=_dt.timedelta(hours=3))
    closed, journal = close(ctx)
    assert closed.lines == ["carameli agent/x-0919 -- needs a database"]
    [found] = journal.findings
    assert (found.kind, found.key) == ("fixer-blocked", "problem-1"), "keyed, so the problem waits"
    assert fix_ledger.read_ledger(ctx.ledger_path)[KEY]["blocked"] == "needs a database"
    assert not (path / fix_reports.BLOCKED_FILE).exists()
    assert (path / "logs" / "fix-blocked.filed.md").exists()
    assert closed.trees == {"problem-1": str(path)}


def test_an_escalation_names_the_newest_tree_and_only_one_after_its_cutoff():
    """a0fb253d: the 10-22 escalation named a 10-05 tree that worked an unrelated runner
    outage under the same problem key."""
    closed = fix_loop.Closed()
    closed.keep_tree("p", "C:/t/new", "2026-10-22T15:30:00+00:00")
    closed.keep_tree("p", "C:/t/old", "2026-10-05T20:00:04+00:00")
    assert closed.trees == {"p": "C:/t/new"}, "read in no order: the later stamp wins"
    assert closed.tree_after("p", "2026-10-19T13:01:11Z") == "C:/t/new"
    assert closed.tree_after("p", "2026-10-22T16:00:00+00:00") == ""
    assert closed.tree_after("p", "") == "C:/t/new"
    assert closed.tree_after("other", "") == ""
    closed.keep_tree("q", "C:/t/unstamped", "")
    assert closed.tree_after("q", "") == "C:/t/unstamped"
    assert closed.tree_after("q", "2026-10-01T00:00:00Z") == "", "no stamp, no claim it is recent"


def test_a_report_that_waits_on_a_pr_is_marked_waiting_and_files_no_finding(ctx, monkeypatch):
    url = "https://github.com/alexandrec90/data-lake/pull/66"
    fix_ledger.record(ctx.ledger_path, KEY, "n", NOW)
    path = tree(
        ctx,
        monkeypatch,
        blocked=f"# Fix blocked\n\nWaits on: {url}\n",
        transcript_age=_dt.timedelta(hours=3),
    )
    closed, journal = close(ctx)
    assert closed.lines == [f"carameli agent/x-0919 -- waits on {url}"]
    assert journal.findings == []
    entry = fix_ledger.read_ledger(ctx.ledger_path)[KEY]
    assert entry["waits"] == url and "blocked" not in entry
    assert (path / "logs" / "fix-blocked.filed.md").exists()


def test_a_friction_line_is_dated_by_the_dispatch_not_by_its_filing(ctx, monkeypatch):
    """b0694bde: a fixer sent at 08:33 reported at 09:30 the empty evidence it was sent
    with. The fix had been resolved at 09:17, so the row read as one that did not hold."""
    sent = NOW - _dt.timedelta(hours=1)
    tree(ctx, monkeypatch, sent=sent, friction="- output.log was 0 bytes\n")
    _, journal = close(ctx)
    [reported] = [f for f in journal.findings if f.kind == "reported"]
    assert reported.started == fix_findings.stamp_of(sent.isoformat())
    assert ("started", reported.started) in reported.fields()


def test_each_friction_line_is_filed_and_the_file_read_once(ctx, monkeypatch):
    path = tree(
        ctx, monkeypatch, friction="- the prompt named logs/gate/ and it was empty\n\n- no .venv\n"
    )
    _, journal = close(ctx)
    reported = [f for f in journal.findings if f.kind == "reported"]
    assert [f.detail for f in reported] == [
        "the prompt named logs/gate/ and it was empty",
        "no .venv",
    ]
    assert all(f.event == fix_findings.FRICTION for f in reported)
    assert (path / "logs" / "friction.filed.md").exists() and not (
        path / fix_reports.FRICTION_FILE
    ).exists()
    # The evidence named the file the pass had just renamed, so every friction row
    # pointed at nothing and a sweep spent a call finding that out.
    for finding in reported:
        assert Path(finding.evidence).is_file(), finding.evidence
        assert finding.detail in Path(finding.evidence).read_text(encoding="utf-8")


def test_a_reports_evidence_outlives_the_tree_it_was_written_in(ctx, monkeypatch):
    """5233840a: two friction groups cited `<box>/logs/friction.filed.md`, and the box was
    reaped once its PR merged, so the fixer sent at them found no evidence at all. The
    copy kept beside the ledger is what the row names; a blocked report's likewise."""
    path = tree(
        ctx,
        monkeypatch,
        blocked="needs a database the box cannot start\n",
        friction="- the prompt named logs/gate/ and it was empty\n",
        transcript_age=_dt.timedelta(hours=3),
    )
    _, journal = close(ctx)
    shutil.rmtree(path)  # reaped
    by_kind = {f.kind: f for f in journal.findings}
    for kind, said in (("reported", "logs/gate/"), ("fixer-blocked", "needs a database")):
        evidence = Path(by_kind[kind].evidence)
        assert evidence.is_relative_to(ctx.devkit_dir), evidence
        assert said in evidence.read_text(encoding="utf-8"), kind


def test_a_line_its_session_fixed_on_this_branch_is_filed_settled_by_that_branch(ctx, monkeypatch):
    """407df645, 6a3312bf, a8142f2a: a fixer's friction lines each said "fixed on this
    branch", were filed open, and sent a second fixer at three fixes already in review."""
    fixed = "evidence rewritten before it was read; fixed on this branch (`fix_findings.kept`)"
    tree(ctx, monkeypatch, friction=f"- {fixed}\n- no .venv\n")
    monkeypatch.setattr(fix_loop, "went_out", lambda path: True)
    _, journal = close(ctx)
    settles = {f.detail: f.settles_with for f in journal.findings if f.kind == "reported"}
    assert settles == {fixed: "agent/x-0919", "no .venv": ""}
    fix_loop.record(ctx, journal)
    [still_open] = triage.open_items(triage.load(ctx.devkit_dir))
    assert still_open.detail == "reported: no .venv", "only what nobody fixed stays open"


def test_a_settled_line_is_settled_as_of_when_its_session_wrote_it(ctx, monkeypatch):
    """f0308756: filed after the tree's PR had merged, the line's resolution discounted
    that merge as older than itself and was reopened. The file's mtime is when the
    session said it fixed it, which the PR shipping that fix follows."""
    path = tree(ctx, monkeypatch, friction="- x; fixed on this branch\n- no .venv\n")
    os.utime(path / fix_reports.FRICTION_FILE, (1_000_000_000, 1_000_000_000))
    monkeypatch.setattr(fix_loop, "went_out", lambda path: True)
    _, journal = close(ctx)
    since = {f.detail: f.since for f in journal.findings if f.kind == "reported"}
    assert since == {"x; fixed on this branch": "2001-09-09T01:46:40+00:00", "no .venv": ""}


def test_a_long_line_keeps_the_fixed_on_this_branch_it_ends_with(ctx, monkeypatch):
    """2d0bc76f: a 460-character line ended "..., fixed on this branch", the friction reader
    cut every line to 400 before anything asked, and the group was filed open against a
    fix already merging on #435. The marker is at the end by the nature of the sentence."""
    fixed = "the triage CLI counted a pending group open; " + "x" * 400 + ", fixed on this branch"
    tree(ctx, monkeypatch, friction=f"- {fixed}\n")
    monkeypatch.setattr(fix_loop, "went_out", lambda path: True)
    _, journal = close(ctx)
    [found] = [f for f in journal.findings if f.kind == "reported"]
    assert (found.detail, found.settles_with) == (fixed, "agent/x-0919")
    fix_loop.record(ctx, journal)
    assert triage.open_items(triage.load(ctx.devkit_dir)) == []


def test_a_fixed_on_this_branch_whose_work_never_went_out_is_filed_open(ctx, monkeypatch):
    """7c16fabc: 5d9806b0 was settled on worktree-rippling-juggling-oasis, whose intent
    had been set aside over 19 uncommitted files -- the fix never reached its PR."""
    tree(ctx, monkeypatch, friction="- x; fixed on this branch\n")
    monkeypatch.setattr(fix_loop, "went_out", lambda path: False)
    _, journal = close(ctx)
    assert [f.settles_with for f in journal.findings if f.kind == "reported"] == [""]
    fix_loop.record(ctx, journal)
    assert len(triage.open_items(triage.load(ctx.devkit_dir))) == 1


def test_a_fixed_on_this_branch_from_a_session_still_at_work_is_held(ctx, monkeypatch):
    """c8d4f66b, 5d8e9962: harvested from peaceful-jumping-cocke a minute after its live
    session wrote them, both fixes still uncommitted there, and filed open -- so a second
    session was sent at a fix the first was still writing."""
    path = tree(
        ctx,
        monkeypatch,
        friction="- x; Fixed on this branch (`y`).\n- no .venv\n",
        transcript_age=_dt.timedelta(minutes=1),
    )
    monkeypatch.setattr(fix_loop, "went_out", lambda path: False)
    closed, journal = close(ctx)
    assert [f for f in journal.findings if f.kind == "reported"] == []
    assert (path / fix_reports.FRICTION_FILE).is_file(), "filed away, its lines were lost"
    assert closed.lines == [
        "carameli agent/x-0919 -- friction held: its session is still at work on a fix"
    ]


def _intent(path: Path, written: _dt.datetime, words: str = "Fix x\n\nbody\n") -> None:
    intent = path / fix_loop.ship_intent.INTENT_FILE
    intent.write_text(words, encoding="utf-8")
    os.utime(intent, (written.timestamp(), written.timestamp()))


def test_a_fixed_on_this_branch_whose_intent_waits_to_ship_is_held(ctx, monkeypatch):
    """3c45a96f, 9f026431: fix-pr-gate-1219's session wrote its intent and stopped; the
    ship was held over a file changed after the intent, and the next pass, reading the
    session quiet, filed both "fixed on this branch" lines open and sent a second fixer at
    fixes waiting in that intent."""
    path = tree(ctx, monkeypatch, friction="- x; fixed on this branch\n")
    _intent(path, NOW - _dt.timedelta(hours=1))
    monkeypatch.setattr(fix_loop, "went_out", lambda path: False)
    closed, journal = close(ctx)
    assert [f for f in journal.findings if f.kind == "reported"] == []
    assert (path / fix_reports.FRICTION_FILE).is_file()
    assert closed.lines == [
        "carameli agent/x-0919 -- friction held: its intent has not shipped yet"
    ]


@pytest.mark.parametrize(
    ("age", "tried", "held"),
    [
        (_dt.timedelta(hours=1), False, True),
        (_dt.timedelta(hours=1), True, False),  # tried: `went_out` reads the outcome
        (_dt.timedelta(days=2), False, False),  # past `PENDING_INTENT_HOLD`: filed open
    ],
)
def test_untried_intent_holds_only_one_the_pass_has_yet_to_try(tmp_path, age, tried, held):
    (tmp_path / "logs").mkdir()
    _intent(tmp_path, NOW - age)
    if tried:
        words = fix_loop.ship_intent.parse_intent("Fix x\n\nbody\n")
        digest = fix_loop.ship_intent.Intent("", tmp_path, "", *words).digest
        fix_loop.ship_intent.write_state(tmp_path, {"stage": "failed", "intent": digest})
    assert fix_loop.untried_intent(tmp_path, NOW) is held


def test_no_intent_holds_nothing(tmp_path):
    assert fix_loop.untried_intent(tmp_path, NOW) is False


def test_a_session_listed_busy_holds_its_claimed_friction_too(ctx, monkeypatch):
    path = tree(ctx, monkeypatch, friction="- x; fixed on this branch\n")
    monkeypatch.setattr(fix_loop, "went_out", lambda path: False)
    monkeypatch.setattr(fix_loop, "session_listing", lambda: [{"cwd": str(path), "status": "busy"}])
    _, journal = close(ctx)
    assert [f for f in journal.findings if f.kind == "reported"] == []


def test_the_held_lines_are_filed_once_the_session_goes_quiet(ctx, monkeypatch):
    tree(
        ctx,
        monkeypatch,
        friction="- x; fixed on this branch\n",
        transcript_age=fix_reports.QUIET_AFTER + _dt.timedelta(minutes=1),
    )
    monkeypatch.setattr(fix_loop, "went_out", lambda path: False)
    _, journal = close(ctx)
    assert [f.settles_with for f in journal.findings if f.kind == "reported"] == [""]


@pytest.mark.parametrize(
    ("friction", "out", "settles"),
    [
        ("- no .venv\n", False, [""]),  # nothing claimed: nothing to wait for
        ("- x; fixed on this branch\n", True, ["agent/x-0919"]),  # the fix already went out
    ],
)
def test_a_live_session_holds_only_a_claim_its_branch_does_not_carry_yet(
    ctx, monkeypatch, friction, out, settles
):
    tree(ctx, monkeypatch, friction=friction, transcript_age=_dt.timedelta(minutes=1))
    monkeypatch.setattr(fix_loop, "went_out", lambda path: out)
    _, journal = close(ctx)
    assert [f.settles_with for f in journal.findings if f.kind == "reported"] == settles


def _porcelain(code: int, out: str):
    seen: list[list[str]] = []

    def run(argv, cwd):
        seen.append(list(argv))
        return subprocess.CompletedProcess(argv, code, out, "")

    return run, seen


@pytest.mark.parametrize(
    ("stage", "code", "porcelain", "expected"),
    [
        (fix_loop.ship_intent.SHIPPED, 0, "", True),
        (fix_loop.ship_intent.SHIPPED, 0, " M scripts/a.py\n", False),
        (fix_loop.ship_intent.SHIPPED, 128, "", False),
        (fix_loop.ship_intent.FAILED, 0, "", False),
        (fix_loop.ship_intent.EMPTY, 0, "", False),
        (None, 0, "", False),
    ],
)
def test_went_out_is_a_shipped_state_over_a_clean_tree(tmp_path, stage, code, porcelain, expected):
    if stage:
        fix_loop.ship_intent.write_state(tmp_path, {"stage": stage})
    run, seen = _porcelain(code, porcelain)
    assert fix_loop.went_out(tmp_path, run) is expected
    assert seen == ([["git", "status", "--porcelain"]] if stage == "shipped" else [])


def test_a_detached_tree_settles_nothing_it_has_no_branch_to_merge(ctx, monkeypatch):
    path = tree(ctx, monkeypatch)
    one = fix_reports.Tree("carameli", path, "", {}, ("x; fixed on this branch",))
    monkeypatch.setattr(fix_loop.fix_reports, "read_trees", lambda root, projects: [one])
    _, journal = close(ctx)
    assert [f.settles_with for f in journal.findings if f.kind == "reported"] == [""]


def test_a_second_filing_keeps_the_lines_the_first_findings_point_at(ctx, monkeypatch):
    path = tree(ctx, monkeypatch, friction="- first\n")
    close(ctx)
    (path / fix_reports.FRICTION_FILE).write_text("- second\n", encoding="utf-8")
    monkeypatch.setattr(
        fix_loop.fix_reports,
        "read_trees",
        lambda root, projects: [
            fix_reports.Tree("carameli", path, "agent/x-0919", {}, ("second",))
        ],
    )
    close(ctx)
    filed = (path / "logs" / "friction.filed.md").read_text(encoding="utf-8")
    assert "first" in filed and "second" in filed


def test_a_session_that_never_started_frees_its_key_and_is_filed_once(ctx, monkeypatch):
    fix_ledger.record(ctx.ledger_path, KEY, "n", NOW - _dt.timedelta(hours=2))
    path = tree(ctx, monkeypatch, sent=NOW - _dt.timedelta(hours=2))
    _, journal = close(ctx)
    [found] = journal.findings
    assert found.kind == "fixer-no-outcome" and "never started" in found.detail
    assert not found.key, "a dead session is re-sent at once, not parked behind its finding"
    assert fix_ledger.read_ledger(ctx.ledger_path)[KEY]["dead"] == "never started"
    assert fix_reports.read_stamp(path)["dead"] == "never started"
    tree(ctx, monkeypatch, sent=NOW - _dt.timedelta(hours=2))  # the same stamp, re-read
    fix_reports.note_on_stamp(path, "dead", "never started")
    assert close(ctx)[1].findings == [], "judged once per dispatch"


def test_a_session_that_never_started_cites_what_its_launcher_said(ctx, monkeypatch):
    """3728bf21: the finding filed the tree alone, so learning that the launcher -- a
    `--disallowedTools` that swallowed the prompt -- was why took a sweep nine calls of
    transcript grepping. The launch record is the evidence, and says it in the detail."""
    path = tree(ctx, monkeypatch, sent=NOW - _dt.timedelta(hours=2))
    done = subprocess.CompletedProcess(["claude"], 1, "", "no prompt given")
    fix_reports.record_launch(path, ["claude", "--bg", "--", "fix it all"], done)
    [found] = close(ctx)[1].findings
    assert found.evidence == str(path / fix_reports.LAUNCH_FILE)
    assert "launcher exited 1" in found.detail


def test_one_launcher_failure_is_one_detail_whichever_branch_it_hit(ctx, monkeypatch):
    """1e5e57f4 and seven more: one unreachable service failed eight hourly re-sends, and
    each finding named its own fresh branch, so the ledger held eight groups for one
    defect. The branch is in the evidence; the detail is what the launcher said."""
    details = []
    for branch in ("agent/fix-0927-6", "agent/fix-0927-7"):
        path = tree(ctx, monkeypatch, sent=NOW - _dt.timedelta(hours=2), branch=branch)
        done = subprocess.CompletedProcess(["claude"], 1, "", "service unreachable")
        fix_reports.record_launch(path, ["claude", "--bg", "--", "fix it all"], done)
        [found] = close(ctx)[1].findings
        details.append(found.detail)
        assert branch not in found.detail
    assert details[0] == details[1]


def test_a_launch_refused_as_untrusted_is_sent_again_and_left_to_a_fixer(ctx, monkeypatch):
    """10a9810d, 18e737b9: productivity-tracker's first fixer was refused with "Workspace
    not trusted" and filed as a session that never started, naming its fresh tree, for
    fixers that could only be refused the same way. Trusting a checkout is a person's."""
    fix_ledger.record(ctx.ledger_path, KEY, "n", NOW - _dt.timedelta(hours=2))
    path = tree(ctx, monkeypatch, sent=NOW - _dt.timedelta(hours=2))
    said = f"{fix_reports.UNTRUSTED_SAID}. Run `claude` in {path} once and accept the trust prompt"
    done = subprocess.CompletedProcess(["claude"], 1, "", said)
    fix_reports.record_launch(path, ["claude", "--bg", "--", "fix it all"], done)
    closed, journal = close(ctx)
    assert closed.lines == [
        f"carameli agent/x-0919 -- {fix_reports.UNTRUSTED}; held until carameli is trusted"
    ]
    [found] = journal.findings
    assert (found.kind, found.project) == (fix_loop.UNTRUSTED_KIND, "carameli")
    assert found.detail == fix_loop.untrusted_detail(ctx.root / "carameli")
    assert str(path) not in found.detail, "the checkout, not the tree a re-send replaces"
    assert found.evidence == str(path / fix_reports.LAUNCH_FILE)
    entry = fix_ledger.read_ledger(ctx.ledger_path)[KEY]
    assert entry["dead"] == fix_reports.UNTRUSTED and fix_ledger.sends(entry) == 0
    row = triage.parse_line(
        fix_findings.harness_events.event_line("0", found.event, found.fields())
    )
    step = f"run `claude` in {ctx.root / 'carameli'} once and accept the trust prompt"
    assert triage.person_step(row) == step
    assert triage.awaiting_person([row]) == {}, "a fixer can trust a checkout: not the owner's"


def test_a_launch_refused_as_untrusted_is_trusted_by_the_pass_and_sent_again(ctx, monkeypatch):
    """A checkout whose prompt the pass can answer (`fix_reports.trust`) files nothing for
    a person: its re-send is the next pass's, as for any interrupted session."""
    fix_ledger.record(ctx.ledger_path, KEY, "n", NOW - _dt.timedelta(hours=2))
    path = tree(ctx, monkeypatch, sent=NOW - _dt.timedelta(hours=2))
    done = subprocess.CompletedProcess(["claude"], 1, "", fix_reports.UNTRUSTED_SAID)
    fix_reports.record_launch(path, ["claude", "--bg", "--", "fix it all"], done)
    answered: list = []
    monkeypatch.setattr(fix_reports, "trust", lambda c: answered.append(c) or True)
    closed, journal = close(ctx)
    assert closed.lines == [
        f"carameli agent/x-0919 -- {fix_reports.UNTRUSTED}; trusted carameli, sent again"
    ]
    assert journal.findings == [] and answered == [ctx.root / "carameli"]
    entry = fix_ledger.read_ledger(ctx.ledger_path)[KEY]
    assert entry["dead"] == fix_reports.UNTRUSTED and fix_ledger.sends(entry) == 0


def test_a_session_gone_quiet_without_an_outcome_is_dead(ctx, monkeypatch):
    tree(ctx, monkeypatch, sent=NOW - _dt.timedelta(hours=5), transcript_age=_dt.timedelta(hours=3))
    _, journal = close(ctx)
    [found] = journal.findings
    assert "ended without an outcome" in found.detail and found.evidence.endswith("s.jsonl")


def test_a_quiet_session_still_listed_with_a_task_out_is_not_filed_as_dead(ctx, monkeypatch):
    """807cd4ac: the pass had the listing that showed the session's process and never
    asked it."""
    path = tree(
        ctx, monkeypatch, sent=NOW - _dt.timedelta(hours=3), transcript_age=_dt.timedelta(hours=2)
    )
    with (fix_reports.transcript_dir(path) / "s.jsonl").open("a", encoding="utf-8") as handle:
        handle.write('{"content":"Command running in background with ID: b8wvvlsck. Output"}\n')
    row = {"kind": "background", "state": "idle", "pid": 7, "sessionId": "s", "cwd": str(path)}
    monkeypatch.setattr(fix_loop, "session_listing", lambda: [row])
    closed, journal = close(ctx)
    assert journal.findings == [] and closed.finished == []
    assert closed.at_work == ["carameli agent/x-0919"], "its friction file is still its own"
    assert "dead" not in fix_reports.read_stamp(path)
    monkeypatch.setattr(fix_loop, "session_listing", list)
    _, journal = close(ctx)
    assert [f.kind for f in journal.findings] == ["fixer-no-outcome"], "no process: it ended"


def test_a_session_the_machine_restarted_under_is_sent_again_not_filed(ctx, monkeypatch):
    """4dc413a1, 9201a08f, e2feebab: the operator powered off at 02:26 on 2026-09-30 with
    three fixers mid-call, and each was filed as a dead fixer for a devkit session to
    investigate, while the two resolvers' lost sends escalated #480 and #482 as blind."""
    fix_ledger.record(ctx.ledger_path, KEY, "n", NOW - _dt.timedelta(minutes=10))
    tree(
        ctx,
        monkeypatch,
        sent=NOW - _dt.timedelta(minutes=10),
        transcript_age=_dt.timedelta(minutes=5),
    )
    restarted = fix_loop.Context(**{**vars(ctx), "booted": NOW - _dt.timedelta(minutes=2)})
    closed, journal = close(restarted)
    assert journal.findings == []
    assert closed.lines == ["carameli agent/x-0919 -- stopped by a restart; sent again"]
    entry = fix_ledger.read_ledger(ctx.ledger_path)[KEY]
    assert entry["dead"] == fix_reports.INTERRUPTED and fix_ledger.sends(entry) == 0


def test_a_session_refused_at_login_is_sent_again_and_filed_once_for_a_person(ctx, monkeypatch):
    """social-scraper #90 and #91's fixers each ended at their first turn on 2026-10-18 on
    `Login expired`, were filed as two fixers that ended without an outcome, and their
    sends spent the day's Dependabot cap. A lapsed login is the machine's, and a person's."""
    sent = NOW - _dt.timedelta(minutes=10)
    fix_ledger.record(ctx.ledger_path, KEY, "n", sent, source="dependabot")
    path = tree(ctx, monkeypatch, sent=sent, transcript_age=_dt.timedelta(minutes=9))
    log = fix_reports.transcript_dir(path) / "s.jsonl"
    with log.open("a", encoding="utf-8") as handle:
        handle.write(
            f'{{"type": "assistant", "timestamp": "{sent.isoformat()}", '
            f'"error": "{fix_reports.LOGIN_REFUSED}", "isApiErrorMessage": true}}\n'
        )
    closed, journal = close(ctx)
    assert closed.lines == ["carameli agent/x-0919 -- logged out; sent again"]
    [found] = journal.findings
    assert (found.kind, found.project, found.detail) == (
        "fixer-login-refused",
        "devkit",
        fix_loop.LOGIN_DETAIL,
    )
    assert found.evidence == str(log)
    entry = fix_ledger.read_ledger(ctx.ledger_path)[KEY]
    assert entry["dead"] == fix_reports.LOGGED_OUT and fix_ledger.sends(entry) == 0
    assert fix_ledger.sent_since(fix_ledger.read_ledger(ctx.ledger_path), "dependabot", sent) == 0


def test_a_session_a_hook_refused_is_sent_again_and_filed_once_for_a_person(ctx, monkeypatch):
    """2a1ea923, 31ba56f2 and 18 more: on 2026-12-01 a user-level UserPromptSubmit hook
    naming an unreadable script refused every dispatched prompt, and each fixer was filed
    as one with no outcome against its own fresh branch -- twenty groups for one hook."""
    sent = NOW - _dt.timedelta(minutes=10)
    fix_ledger.record(ctx.ledger_path, KEY, "n", sent)
    path = tree(ctx, monkeypatch, sent=sent, transcript_age=_dt.timedelta(minutes=9))
    log = fix_reports.transcript_dir(path) / "s.jsonl"
    said = '[python "C:/x/task_slug.py"]: can\'t open file: [Errno 13] Permission denied'
    with log.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {
                    "type": "system",
                    "timestamp": sent.isoformat(),
                    "content": f"UserPromptSubmit operation blocked by hook:\n{said}\n",
                    "promptSubmitEnding": {"ending": {"kind": fix_reports.HOOK_REFUSED}},
                }
            )
            + "\n"
        )
    closed, journal = close(ctx)
    assert closed.lines == ["carameli agent/x-0919 -- refused its prompt by a hook; sent again"]
    [found] = journal.findings
    assert (found.kind, found.project) == (fix_loop.HOOK_KIND, "devkit")
    assert found.detail == fix_loop.hook_detail(said)
    assert said in found.detail and fix_loop.triage.PERSON_STEP in found.detail
    assert found.evidence == str(log)
    entry = fix_ledger.read_ledger(ctx.ledger_path)[KEY]
    assert entry["dead"] == fix_reports.HOOK_BLOCKED and fix_ledger.sends(entry) == 0


def test_judge_machine_death_files_a_hook_refusal_with_no_transcript_by_its_kind(ctx):
    """Every MACHINE_DEATHS state is a re-send; a hook refusal with no transcript to read
    the hook from still files the one group."""
    assert fix_reports.HOOK_BLOCKED in fix_loop.MACHINE_DEATHS
    assert fix_reports.NO_OUTCOME not in fix_loop.MACHINE_DEATHS
    dead = fix_reports.Tree("carameli", ctx.root / "t", "agent/x", {"key": KEY}, ())
    journal = fix_findings.Journal(ctx.devkit_dir)
    lines = fix_loop.judge_machine_death(ctx, dead, "w", fix_reports.HOOK_BLOCKED, "", journal)
    assert lines == ["w -- refused its prompt by a hook; sent again"]
    [found] = journal.findings
    assert found.detail == fix_loop.hook_detail("a UserPromptSubmit hook refused the prompt")


def test_a_session_cut_off_from_the_api_is_sent_again_not_filed(ctx, monkeypatch):
    """87308413, 9f3365ec, ea559e66, 1f71e4cf: four ledger fixers in a row on 2026-11-12
    each replied "API Error: Can't reach the API server ... (ENOTFOUND)" and nothing else,
    a night without DNS, and each was filed as a fixer that ended without an outcome."""
    sent = NOW - _dt.timedelta(minutes=10)
    fix_ledger.record(ctx.ledger_path, KEY, "n", sent)
    path = tree(ctx, monkeypatch, sent=sent, transcript_age=_dt.timedelta(minutes=9))
    log = fix_reports.transcript_dir(path) / "s.jsonl"
    with log.open("a", encoding="utf-8") as handle:
        handle.write(
            f'{{"type": "assistant", "timestamp": "{sent.isoformat()}", "error": '
            f'"server_error", "apiError": "{fix_reports.API_UNREACHABLE}", '
            f'"isApiErrorMessage": true}}\n'
        )
    closed, journal = close(ctx)
    assert journal.findings == []
    assert closed.lines == ["carameli agent/x-0919 -- cut off from the API; sent again"]
    entry = fix_ledger.read_ledger(ctx.ledger_path)[KEY]
    assert entry["dead"] == fix_reports.OFFLINE and fix_ledger.sends(entry) == 0


def test_a_session_whose_login_was_refused_is_one_group_awaiting_a_person(ctx, monkeypatch):
    """2621edbf, 5eae232b, 8c96282b, b50ced67, 742cfe40: on 2026-10-18 five fixers in two
    projects each replied "Login expired" and nothing else. Each was filed as a dead
    fixer naming its tree, so five groups, and the sweep sent at the first died the same
    way and became the next. The login is the machine's: one group, which a person owns."""
    refused = json.dumps(
        {
            "type": "assistant",
            "timestamp": (NOW - _dt.timedelta(hours=3)).isoformat(),
            "error": fix_reports.LOGIN_REFUSED,
            "isApiErrorMessage": True,
        }
    )
    found = []
    for branch in ("agent/fix-harness-ledger-1018-2", "agent/fix-harness-ledger-1018-3"):
        fix_ledger.record(ctx.ledger_path, KEY, "n", NOW - _dt.timedelta(hours=5))
        path = tree(
            ctx,
            monkeypatch,
            sent=NOW - _dt.timedelta(hours=5),
            transcript_age=_dt.timedelta(hours=3),
            branch=branch,
        )
        log = fix_reports.transcript_dir(path) / "s.jsonl"
        with log.open("a", encoding="utf-8") as handle:
            handle.write(refused + "\n")
        closed, journal = close(ctx)
        [one] = journal.findings
        found.append(one)
        assert closed.lines == [f"carameli {branch} -- {fix_reports.LOGGED_OUT}; sent again"]
        entry = fix_ledger.read_ledger(ctx.ledger_path)[KEY]
        assert entry["dead"] and fix_ledger.sends(entry) == 0, "no attempt spent"
    assert found[0].detail == found[1].detail and found[0].project == "devkit"
    assert found[0].kind == "fixer-login-refused" and found[0].evidence == str(log)
    line = fix_findings.harness_events.event_line("0", found[0].event, found[0].fields())
    row = triage.parse_line(line)
    assert triage.person_step(row) == "run `claude auth login` on this machine"
    assert triage.awaiting_person([row]) == {row.signature: triage.person_step(row)}


def login_row(when: _dt.datetime) -> str:
    """A `fixer-login-refused` ledger row stamped `when`, as `judge_dead` files it."""
    found = fix_findings.Finding(fix_loop.LOGIN_KIND, "devkit", fix_loop.LOGIN_DETAIL)
    return fix_findings.harness_events.event_line(when.isoformat(), found.event, found.fields())


def seed(ctx, *rows: str) -> None:
    (ctx.devkit_dir / "logs").mkdir(parents=True, exist_ok=True)
    text = "".join(row + "\n" for row in rows)
    (ctx.devkit_dir / "logs" / "harness-events.log").write_text(text, encoding="utf-8")


def finished_tree(ctx, monkeypatch, began: _dt.datetime) -> Path:
    """A stamped tree whose session began at `began` and left a ship intent: `DONE`."""
    path = tree(ctx, monkeypatch, sent=began - _dt.timedelta(minutes=1), transcript_age=NOW - began)
    (path / "logs" / "ship-intent.md").write_text("Fix x\n", encoding="utf-8")
    return path


def test_a_fixer_that_reached_an_outcome_retires_an_older_login_refusal(ctx, monkeypatch):
    """26291670 told the morning toast to run `claude auth login` for three days after
    fixers were finishing again: nothing retired it but a person, who had nothing to do.
    A session that began after the row and reached an outcome is the proof it asked for."""
    began = NOW - _dt.timedelta(minutes=50)
    old, later = login_row(NOW - _dt.timedelta(hours=3)), login_row(NOW - _dt.timedelta(minutes=5))
    other = f"{(NOW - _dt.timedelta(hours=4)).isoformat()}\tevent=fix-pass-finding\tproject=devkit\tdetail=x"
    seed(ctx, other, old, later)
    finished_tree(ctx, monkeypatch, began)
    closed, _ = close(ctx)
    assert closed.signed_in == began.isoformat(timespec="seconds")
    note = f"the login works again: a fixer session begun at {closed.signed_in} reached an outcome"
    assert f"retired [{triage.item_id(old)}] -- {note}" in closed.verified
    still = {i.id for i in triage.open_items(triage.load(ctx.devkit_dir))}
    assert still == {triage.item_id(other), triage.item_id(later)}, "a later refusal stays"


def test_no_finished_fixer_retires_no_login_refusal(ctx, monkeypatch):
    row = login_row(NOW - _dt.timedelta(hours=3))
    seed(ctx, row)
    tree(
        ctx,
        monkeypatch,
        sent=NOW - _dt.timedelta(minutes=10),
        transcript_age=_dt.timedelta(minutes=5),
    )
    closed, _ = close(ctx)
    assert closed.signed_in == ""
    assert [i.id for i in triage.open_items(triage.load(ctx.devkit_dir))] == [triage.item_id(row)]


def test_retire_login_with_no_sign_in_or_nothing_older_resolves_nothing(ctx):
    row = login_row(NOW - _dt.timedelta(hours=3))
    seed(ctx, row)
    assert fix_loop.retire_login(ctx, "") == []
    earlier = fix_findings.stamp_of((NOW - _dt.timedelta(hours=4)).isoformat())
    assert fix_loop.retire_login(ctx, earlier) == [], "a refusal filed after the session"
    assert [i.id for i in triage.open_items(triage.load(ctx.devkit_dir))] == [triage.item_id(row)]
    later = fix_findings.stamp_of(NOW.isoformat())
    [line] = fix_loop.retire_login(ctx, later)
    assert line.startswith(f"retired [{triage.item_id(row)}] -- the login works again")
    assert triage.open_items(triage.load(ctx.devkit_dir)) == []


def test_login_refused_reads_only_this_machines_open_refusal():
    """Each PC's login is its own: another PC's refusal, or one already retired, says
    nothing about whether a send from here may hold a claim (`fix_claims.Turn.held`)."""
    row = login_row(NOW - _dt.timedelta(hours=1)) + "\thost=pc-a"
    history = [triage.parse_line(row)]
    assert fix_loop.login_refused(history, "pc-a")
    assert not fix_loop.login_refused(history, "pc-b")
    assert not fix_loop.login_refused([], "pc-a")
    assert not fix_loop.login_refused(None, "pc-a")
    other = f"{NOW.isoformat()}\tevent=fix-pass-finding\tproject=devkit\tdetail=x\thost=pc-a"
    assert not fix_loop.login_refused([triage.parse_line(other)], "pc-a")
    resolved = triage.parse_line(
        f"{NOW.isoformat()}\tevent=triage-resolved\tref={triage.item_id(row)}\tnote=back"
    )
    assert not fix_loop.login_refused([*history, resolved], "pc-a")


def untrusted_row(ctx, project: str, when: _dt.datetime = NOW) -> str:
    """A `fixer-workspace-untrusted` ledger row, as `judge_dead` and `fix_send` file it."""
    detail = fix_loop.untrusted_detail(ctx.root / project)
    found = fix_findings.Finding(fix_loop.UNTRUSTED_KIND, project, detail)
    return fix_findings.harness_events.event_line(when.isoformat(), found.event, found.fields())


def test_awaiting_trust_names_each_project_with_an_open_refusal(ctx):
    row = untrusted_row(ctx, "photolab")
    seed(ctx, row, untrusted_row(ctx, "carameli"), login_row(NOW))
    history = triage.load(ctx.devkit_dir)
    assert fix_loop.awaiting_trust(history) == {"photolab", "carameli"}
    triage.resolve([triage.item_id(row)], "trusted", root=ctx.devkit_dir)
    assert fix_loop.awaiting_trust(triage.load(ctx.devkit_dir)) == {"carameli"}


def test_retire_trusted_retires_only_a_checkout_now_trusted(ctx, monkeypatch):
    """1d0d0887: photolab's launches stopped being refused by 2026-11-04, and the group
    stayed open telling the morning toast to trust it. Nothing else retires one."""
    row = untrusted_row(ctx, "photolab")
    other = untrusted_row(ctx, "carameli")
    seed(ctx, row, other)
    monkeypatch.setattr(fix_reports, "trusted", lambda checkout: checkout.name == "photolab")
    [line] = fix_loop.retire_trusted(ctx)
    assert line.startswith(f"retired [{triage.item_id(row)}] -- ")
    assert "photolab is trusted now" in line
    left = triage.open_items(triage.load(ctx.devkit_dir))
    assert [item.id for item in left] == [triage.item_id(other)]


DOCKER_CAUSE = f"error: Docker Desktop is not running -- {triage.PERSON_STEP} start Docker Desktop"


def collectors_failed(when: _dt.datetime, host: str = "", cause: str = DOCKER_CAUSE) -> str:
    """A `log-wrap.py --always` row for a failed Collectors run, awaiting a person."""
    row = (
        ("host", host or triage.harness_events.host_name()),
        ("project", "devkit"),
        ("message", "unattended task 'Scheduled: Collectors' failed"),
        ("cause", cause),
    )
    return triage.harness_events.event_line(when.isoformat(), fix_loop.FAILED_RUN_EVENT, row)


def _collectors_ran(ctx, when: _dt.datetime, code: int) -> None:
    """The per-run artifact `log-wrap.py --always` writes, `when` in local wall time."""
    local = when.astimezone().replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")
    logs = ctx.devkit_dir / "logs"
    logs.mkdir(exist_ok=True)
    (logs / "scheduled-collectors.log").write_text(
        "# source: devkit scripts/log-wrap.py\n# task: Scheduled: Collectors\n"
        f"# when: {local}\n# exit: {code}\n# result: passed\n",
        encoding="utf-8",
    )


def test_a_person_step_job_that_passed_since_is_retired(ctx):
    """f26e1145: "start Docker Desktop" sat in the toast for a month after its last
    failure, while the job passed every fifteen minutes."""
    older, newer = (collectors_failed(NOW - _dt.timedelta(hours=h)) for h in (3, 2))
    seed(ctx, older, newer)
    _collectors_ran(ctx, NOW - _dt.timedelta(hours=1), 0)
    [line] = fix_loop.retire_passed_jobs(ctx)
    assert line.startswith("retired [") and "Scheduled: Collectors passed at " in line
    assert triage.open_items(triage.load(ctx.devkit_dir)) == []


@pytest.mark.parametrize(
    ("ran", "code"),
    [(-3, 0), (-1, 1)],
    ids=["passed-before-the-failure", "failed-again"],
)
def test_a_person_step_job_not_passed_since_stays_open(ctx, ran, code):
    seed(ctx, collectors_failed(NOW - _dt.timedelta(hours=2)))
    _collectors_ran(ctx, NOW + _dt.timedelta(hours=ran), code)
    assert fix_loop.retire_passed_jobs(ctx) == []
    assert len(triage.open_items(triage.load(ctx.devkit_dir))) == 1


def test_a_pass_that_still_names_the_step_does_not_retire_it(ctx):
    """c385011e: the scrape passed every half hour while X was paused on the owner's lock,
    and each pass took the step off their list."""
    seed(ctx, collectors_failed(NOW - _dt.timedelta(hours=2)))
    _collectors_ran(ctx, NOW - _dt.timedelta(hours=1), 0)
    artifact = ctx.devkit_dir / "logs" / "scheduled-collectors.log"
    ran = artifact.read_text(encoding="utf-8")
    step = f"{triage.PERSON_STEP} start Docker Desktop"
    artifact.write_text(f"{ran}\nok -- x -- {step} -- details in x.json\n", encoding="utf-8")
    assert fix_loop.retire_passed_jobs(ctx) == []
    artifact.write_text(f"{ran}\nok -- {triage.PERSON_STEP} another\n", encoding="utf-8")
    assert len(fix_loop.retire_passed_jobs(ctx)) == 1, "another step's is not this one's"


def test_a_run_with_no_artifact_owes_nothing(tmp_path):
    assert not fix_loop.still_owed(tmp_path, "Scheduled: Collectors", "start Docker Desktop")


def test_a_person_step_job_with_no_artifact_stays_open(ctx):
    seed(ctx, collectors_failed(NOW - _dt.timedelta(hours=2)))
    assert fix_loop.retire_passed_jobs(ctx) == []


def test_a_person_step_job_another_machine_failed_stays_open(ctx):
    """This machine's artifact cannot speak for another's runs."""
    seed(
        ctx,
        collectors_failed(NOW - _dt.timedelta(hours=3)),
        collectors_failed(NOW - _dt.timedelta(hours=2), host="other-pc"),
    )
    _collectors_ran(ctx, NOW, 0)
    assert fix_loop.retire_passed_jobs(ctx) == []


def test_a_failed_job_a_fixer_owns_is_not_retired_by_its_pass(ctx):
    """Only a person's step is retired here; a fixer's group goes through `_verify`."""
    seed(ctx, collectors_failed(NOW - _dt.timedelta(hours=2), cause="error: a bug"))
    _collectors_ran(ctx, NOW, 0)
    assert fix_loop.retire_passed_jobs(ctx) == []


def test_last_pass_reads_only_a_passing_header(tmp_path):
    assert fix_loop.last_pass(tmp_path, "Scheduled: Collectors") is None
    (tmp_path / "logs").mkdir()
    artifact = tmp_path / "logs" / "scheduled-collectors.log"
    artifact.write_text("# task: x\n# when: 2026-11-21 21:48:30\n# exit: 0\n", encoding="utf-8")
    assert fix_loop.last_pass(tmp_path, "Scheduled: Collectors") == _dt.datetime(
        2026, 11, 21, 21, 48, 30
    ).astimezone(_dt.UTC)
    artifact.write_text("# task: x\n# when: 2026-11-21 21:48:30\n# exit: 2\n", encoding="utf-8")
    assert fix_loop.last_pass(tmp_path, "Scheduled: Collectors") is None


def power_on_row(project: str, step: str) -> str:
    """A finding awaiting a person to bring a PC back onto the tailnet."""
    detail = f"collector: {project}: health check failing: social -- {triage.PERSON_STEP} {step}"
    found = fix_findings.Finding(fix_loop.COLLECTOR_KIND, project, detail)
    return fix_findings.harness_events.event_line(NOW.isoformat(), found.event, found.fields())


def tailnet(online: bool) -> str:
    peer = {"HostName": "desktop-b9fc8vp", "TailscaleIPs": ["100.76.121.58"], "Online": online}
    return json.dumps({"Self": {"HostName": "desk"}, "Peer": {"k": peer}})


def test_retire_rejoined_retires_a_power_on_step_once_the_pc_is_back(ctx):
    """The regression (fleet audit 2026-12-11): desktop-b9fc8vp answered over the tailnet
    while 114ca82d and ee5e338e still told the person to power it on."""
    row = power_on_row(
        "ibkr_trader",
        "power on desktop-b9fc8vp (100.76.121.58) and let it rejoin the tailnet, or retire it",
    )
    other = login_row(NOW)
    seed(ctx, row, other)
    assert fix_loop.retire_rejoined(ctx, lambda: tailnet(False)) == []
    [line] = fix_loop.retire_rejoined(ctx, lambda: tailnet(True))
    assert line.startswith(f"retired [{triage.item_id(row)}] -- desktop-b9fc8vp is on the tailnet")
    left = triage.open_items(triage.load(ctx.devkit_dir))
    assert [item.id for item in left] == [triage.item_id(other)]


def test_retire_rejoined_with_no_power_on_step_open_asks_nothing(ctx):
    seed(ctx, login_row(NOW))

    def asked() -> str:
        raise AssertionError("no such row, no `tailscale status`")

    assert fix_loop.retire_rejoined(ctx, asked) == []


def disk_row(host: str) -> str:
    """A `disk-held` finding as `fix-pass.reclaim_disk` files it, on `host`."""
    found = fix_findings.Finding(fix_loop.DISK_KIND, "devkit", "disk-held: staging -- x")
    fields = (*found.fields(), ("host", host))
    return fix_findings.harness_events.event_line(NOW.isoformat(), found.event, fields)


def rmdir_row(host: str, path: str) -> str:
    """The `pytest-root-unreadable` finding a fixer filed on desktop-ml5f3pj, on `host`."""
    detail = f'{path} refuses a listing -- a person\'s step: run `rmdir /s /q "{path}"`'
    found = fix_findings.Finding("pytest-root-unreadable", "devkit", detail)
    fields = (*found.fields(), ("host", host))
    return fix_findings.harness_events.event_line(NOW.isoformat(), found.event, fields)


def test_retire_cleared_paths_retires_this_pcs_row_once_its_tree_is_gone(ctx, tmp_path):
    """2026-12-18: the pytest-of-alexa row told the person to `rmdir` and then retire it
    by hand; nothing checked the tree."""
    gone = str(tmp_path / "pytest-of-x")
    mine = rmdir_row(triage.harness_events.host_name(), gone)
    peers = rmdir_row("some-other-pc", gone)
    seed(ctx, mine, peers)
    asked: list[str] = []
    still = fix_loop.retire_cleared_paths(
        ctx, lambda _path: False, lambda v: asked.append(v) or "x"
    )
    assert asked == ["clear-pytest-roots"], "a pytest root still there is the worker's"
    assert still == [f"[{triage.item_id(mine)}] x"]
    [line] = fix_loop.retire_cleared_paths(ctx, ask=lambda _v: pytest.fail("cleared: no ask"))
    assert line.startswith(f"retired [{triage.item_id(mine)}] -- {gone} is gone")
    left = triage.open_items(triage.load(ctx.devkit_dir))
    assert [item.id for item in left] == [triage.item_id(peers)], "a peer's tree is not read here"


def test_a_tree_that_is_not_a_pytest_root_is_not_asked_of_the_worker(ctx, tmp_path):
    seed(ctx, rmdir_row(triage.harness_events.host_name(), str(tmp_path / "other")))
    asked: list[str] = []
    assert fix_loop.retire_cleared_paths(ctx, lambda _p: False, asked.append) == []
    assert asked == []


def test_path_cleared_is_true_for_a_missing_or_listable_tree_only(tmp_path, monkeypatch):
    assert fix_loop.path_cleared(tmp_path / "absent")
    assert fix_loop.path_cleared(tmp_path)

    def refused(_path):
        raise PermissionError("access is denied")

    monkeypatch.setattr(fix_loop.os, "scandir", refused)
    assert not fix_loop.path_cleared(tmp_path)


def test_retire_disk_freed_retires_this_pcs_row_once_the_drive_is_above_the_floor(ctx):
    """The regression (fleet audit 2026-12-14): caedacbe told the person to run cleanmgr
    on desktop-900mt6f for days after its drive had gone from 7.8 GB to 35 GB free."""
    mine = disk_row(triage.harness_events.host_name())
    peers = disk_row("some-other-pc")
    seed(ctx, mine, peers)
    below = fix_loop.job_claims.DISK_FLOOR_MB - 1
    assert fix_loop.retire_disk_freed(ctx, lambda: below) == []
    assert fix_loop.retire_disk_freed(ctx, lambda: None) == []
    [line] = fix_loop.retire_disk_freed(ctx, lambda: 35_000)
    assert line.startswith(f"retired [{triage.item_id(mine)}] -- the drive is above the disk floor")
    left = triage.open_items(triage.load(ctx.devkit_dir))
    assert [item.id for item in left] == [triage.item_id(peers)]


def test_retire_disk_freed_with_no_row_open_reads_no_disk(ctx):
    seed(ctx, login_row(NOW))

    def asked() -> int:
        raise AssertionError("no such row, no disk probe")

    assert fix_loop.retire_disk_freed(ctx, asked) == []


def test_retire_trusted_with_nothing_open_reads_nothing(ctx, monkeypatch):
    def asked(_checkout):
        raise AssertionError("no row, no read of the login's own file")

    monkeypatch.setattr(fix_reports, "trusted", asked)
    assert fix_loop.retire_trusted(ctx) == []


def stall_row(project: str, name: str) -> str:
    detail = f"waiting since 2026-11-13T22:27: {name} -- held until the harness is clean"
    found = fix_findings.Finding("stalled", project, detail)
    return fix_findings.harness_events.event_line(NOW.isoformat(), found.event, found.fields())


def test_retire_unstalled_retires_a_stall_whose_wait_the_last_pass_dropped(ctx):
    """68e4b506 and five more: local-e2e stalls a pass on the code before #787 filed
    stayed open after the next pass stopped making the waits."""
    gone = stall_row("roguelike", "roguelike origin/main (local e2e)")
    held = stall_row("carameli", "carameli #526")
    seed(ctx, gone, held)
    row = {"when": NOW.isoformat(), "waiting": {"carameli #526": "held"}, "skipped": {}}
    ctx.history_path.write_text(json.dumps(row) + "\n", encoding="utf-8")
    [line] = fix_loop.retire_unstalled(ctx)
    assert line.startswith(f"retired [{triage.item_id(gone)}] -- the wait it names is gone")
    left = triage.open_items(triage.load(ctx.devkit_dir))
    assert [item.id for item in left] == [triage.item_id(held)]


def test_retire_unstalled_with_no_history_retires_nothing(ctx):
    seed(ctx, stall_row("roguelike", "roguelike origin/main (local e2e)"))
    ctx.history_path.unlink(missing_ok=True)
    assert fix_loop.retire_unstalled(ctx) == []
    assert len(triage.open_items(triage.load(ctx.devkit_dir))) == 1


def tripwire_row(project: str, detail: str) -> str:
    found = fix_findings.Finding(fix_loop.fix_tripwires.KIND, project, detail)
    return fix_findings.harness_events.event_line(NOW.isoformat(), found.event, found.fields())


def test_retire_untripped_retires_a_moved_tripwire_and_keeps_a_live_one(ctx):
    tw = fix_loop.fix_tripwires
    live = fix_findings.Finding(tw.KIND, "roguelike", "roguelike #1 open past 12h -- x")
    gone = tripwire_row("roguelike", "roguelike #2 open past 12h -- x")
    unread = tripwire_row("data-lake", "data-lake main red past 6h -- x")
    seed(ctx, tripwire_row("roguelike", live.detail), gone, unread)
    trips = tw.Trips(findings=[live], read={"roguelike", tw.SPIRAL})
    [line] = fix_loop.retire_untripped(ctx, trips)
    assert line.startswith(f"retired [{triage.item_id(gone)}] -- the tripwire no longer trips")
    assert len(triage.open_items(triage.load(ctx.devkit_dir))) == 2


def test_a_tripwire_found_by_the_pass_is_journalled_for_the_devkit_session(ctx, monkeypatch):
    tw = fix_loop.fix_tripwires
    found = fix_findings.Finding(tw.KIND, "roguelike", "roguelike #1 open past 12h -- x")
    given: list = []

    def tripped(*_args, history):
        given.append(history)
        return tw.Trips(findings=[found], read={"roguelike"})

    monkeypatch.setattr(tw, "tripped", tripped)
    ctx.history_path.parent.mkdir(parents=True, exist_ok=True)
    ctx.history_path.write_text('{"when": "x", "waiting": {}}\n', encoding="utf-8")
    _, journal = close(ctx)
    assert found in journal.findings
    assert given == [[{"when": "x", "waiting": {}}]], "a hold on a site is read off the history"


def test_a_collector_whose_pc_just_came_back_is_not_journalled_yet(ctx, monkeypatch):
    tw = fix_loop.fix_tripwires
    off, on = (
        tw.IdleCollector(tw.KIND, "devkit", f"{name} idle", collector=name, off=name == "a")
        for name in ("a", "b")
    )
    monkeypatch.setattr(tw, "tripped", lambda *_a, history: tw.Trips(findings=[off, on]))
    _, journal = close(ctx)
    assert off in journal.findings and on not in journal.findings


def test_a_plan_retires_no_login_refusal(ctx, monkeypatch):
    row = login_row(NOW - _dt.timedelta(hours=3))
    seed(ctx, row)
    finished_tree(ctx, monkeypatch, NOW - _dt.timedelta(minutes=50))
    plan = fix_loop.Context(**{**vars(ctx), "mode": fix_cycle.PLAN})
    fix_loop.close(plan, fix_findings.Journal(ctx.devkit_dir))
    assert [i.id for i in triage.open_items(triage.load(ctx.devkit_dir))] == [triage.item_id(row)]


def test_a_tree_with_a_session_at_work_is_named_for_the_record(ctx, monkeypatch):
    tree(
        ctx,
        monkeypatch,
        sent=NOW - _dt.timedelta(minutes=10),
        transcript_age=_dt.timedelta(minutes=2),
    )
    closed, _ = close(ctx)
    assert closed.at_work == ["carameli agent/x-0919"]


def test_person_steps_name_each_awaited_step_and_owed_counts_the_rest(ctx):
    """The dashboard's alerts and its fixers verdict (`devkit_dashboard.passes_view`): an
    owner's step is owed to the owner, every other open group to a fixer -- a step a fixer
    can take included."""
    row = hook_row()
    fixers = hook_row("fix the hook")
    seed(ctx, row, fixers, f"{NOW.isoformat()}\tevent=fix-pass-finding\tproject=devkit\tdetail=x")
    assert fix_loop.person_steps(ctx) == [
        "make homelab public -- then: python scripts/harness_triage.py "
        f"--resolve-like {triage.item_id(row)} --note '<the step taken>'"
    ]
    assert fix_loop.owed(ctx) == 2


def hook_row(step: str = "make homelab public") -> str:
    """An owner's step no pass step retires (`fixer-prompt-blocked`)."""
    detail = f"a hook refuses every prompt for {step} -- a person's step: {step}"
    found = fix_findings.Finding(fix_loop.HOOK_KIND, "devkit", detail)
    return fix_findings.harness_events.event_line(NOW.isoformat(), found.event, found.fields())


def test_a_step_the_pass_retires_itself_carries_no_resolve_command(ctx):
    """2026-12-18: the dashboard told the person to retire a login row by hand, which
    `retire_login` does once a session reaches an outcome again."""
    seed(ctx, login_row(NOW - _dt.timedelta(hours=3)))
    assert fix_loop.person_steps(ctx) == ["run `claude auth login` on this machine"]


def test_a_peer_that_drains_nothing_has_its_step_shown_here_with_its_pc(ctx, monkeypatch):
    """desktop-b9fc8vp's `claude auth login` sat on b9fc8vp alone, which nobody sits at
    (fleet audit 2026-12-11): mirrored here (`ledger_mirror.py`), it names its PC."""
    monkeypatch.setenv("DEVKIT_HOST", "pc-a")
    row = login_row(NOW - _dt.timedelta(hours=3)) + "\thost=pc-b"
    where = ctx.devkit_dir / triage.PEERS_DIR
    where.mkdir(parents=True)
    (where / "harness-events-pc-b.log").write_text(row + "\n", encoding="utf-8")
    (where / triage.DRAINS).write_text('{"harness-events-pc-b.log": false}', encoding="utf-8")
    assert fix_loop.person_steps(ctx) == ["on pc-b: run `claude auth login` on this machine"]
    assert fix_loop.backlog(ctx) == 1 and fix_loop.owed(ctx) == 0


def test_an_empty_ledger_owes_nothing_and_awaits_no_one(ctx):
    assert fix_loop.person_steps(ctx) == [] and fix_loop.owed(ctx) == 0


def test_judging_a_dead_session_in_plan_mode_files_it_and_writes_nothing(ctx, monkeypatch):
    fix_ledger.record(ctx.ledger_path, KEY, "n", NOW)
    path = tree(ctx, monkeypatch, sent=NOW - _dt.timedelta(hours=5))
    [one] = fix_reports.read_trees(ctx.root, ctx.projects)
    plan = fix_loop.Context(**{**vars(ctx), "mode": fix_cycle.PLAN})
    journal = fix_findings.Journal(ctx.devkit_dir)
    where = "carameli agent/x-0919"
    assert fix_loop.judge_dead(plan, one, where, fix_reports.NO_OUTCOME, "t.jsonl", journal) == []
    assert [f.kind for f in journal.findings] == ["fixer-no-outcome"]
    restart = fix_reports.INTERRUPTED
    assert fix_loop.judge_dead(plan, one, where, restart, "t.jsonl", journal) == [
        f"{where} -- {restart}; sent again"
    ]
    assert len(journal.findings) == 1, "a restart files nothing"
    assert "dead" not in fix_ledger.read_ledger(ctx.ledger_path)[KEY]
    assert "dead" not in fix_reports.read_stamp(path)


def test_a_working_devkit_session_is_the_harness_busy(ctx, monkeypatch):
    path = tree(
        ctx,
        monkeypatch,
        key=UPSTREAM_KEY,
        sent=NOW - _dt.timedelta(hours=1),
        transcript_age=_dt.timedelta(minutes=5),
    )
    closed, journal = close(ctx)
    assert closed.harness_busy == str(path) and journal.findings == []


def test_a_working_sweep_of_the_ledger_alone_is_the_harness_busy(ctx, monkeypatch):
    """The shape every sweep of 2026-09-26 had: one ledger failure sent upstream. Its key
    starts `ledger:`, a prefix test for `upstream:` missed it, and the pass sent 0926-16
    over -15 and 0926-18 over -17 (028731f9, 9cbdc674)."""
    path = tree(
        ctx,
        monkeypatch,
        key="ledger:devkit:0:a81ffd55430d:f6b83153228a:upstream",
        sent=NOW - _dt.timedelta(minutes=9),
        transcript_age=_dt.timedelta(minutes=1),
    )
    closed, _ = close(ctx)
    assert closed.harness_busy == str(path)


def test_a_session_still_busy_after_its_intent_holds_its_tree_and_the_harness(ctx, monkeypatch):
    """#422's own sweep had written its intent and was still mid-merge when the pass sent
    a resolver into the same tree (d821bd8f). Its transcript is the stamped one, so only
    the session listing can say it is still at work."""
    path = tree(
        ctx,
        monkeypatch,
        key="ledger:devkit:0:895d547878e6:6f7d5e150831:upstream",
        sent=NOW - _dt.timedelta(minutes=30),
        transcript_age=_dt.timedelta(minutes=1),
    )
    (path / "logs" / "ship-intent.md").write_text("S\n", encoding="utf-8")
    closed, _ = close(ctx)
    assert closed.busy == {} and closed.harness_busy == "", "idle: finished, holds nothing"
    listed = [{"kind": "background", "state": "working", "cwd": str(path)}]
    monkeypatch.setattr(fix_loop, "session_listing", lambda: listed)
    closed, _ = close(ctx)
    assert closed.busy == {("carameli", "agent/x-0919"): str(path)}
    assert closed.harness_busy == str(path)


def test_the_session_listing_is_read_from_claude_agents(monkeypatch):
    rows = '[{"kind": "background", "state": "working", "cwd": "C:\\\\ws\\\\t"}]'
    seen = []

    def runner(argv, **_kwargs):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, rows, "")

    monkeypatch.setattr(fix_loop.ship_intent, "run_quiet", runner)
    listing = fix_loop.session_listing()
    assert fix_loop.bg_sessions.working(listing) == frozenset({"c:/ws/t"})
    assert seen == [["claude", "agents", "--json"]]


def test_a_row_an_open_prs_detector_no_longer_files_is_resolved_against_that_pr(ctx, monkeypatch):
    """fc786188 was filed by main's detector while open #420 already stopped it, and a
    sweep was sent at it (20fe4a86)."""
    fix_findings.record_all(
        [fix_findings.Finding("environment", "devkit", "d", event=fix_findings.FRICTION)],
        [],
        ctx.devkit_dir,
    )
    [row] = triage.open_items(triage.load(ctx.devkit_dir))
    fix = fix_loop.friction_pending.Fix("420", "worktree-hazy", "src")
    monkeypatch.setattr(fix_loop.friction_pending, "detector_fixes", lambda gh, git: [fix])
    monkeypatch.setattr(
        fix_loop.friction_pending, "outdated_on", lambda f, items: [(i.id, "gone") for i in items]
    )
    plan = fix_loop.Context(
        *[getattr(ctx, n) for n in ("root", "projects", "devkit_dir")],
        ctx.ledger_path,
        ctx.history_path,
        fix_cycle.PLAN,
        NOW,
    )
    assert fix_loop.recheck_open(plan) == [f"would hold [{row.id}] on #420"]
    assert triage.open_items(triage.load(ctx.devkit_dir)) != []
    assert fix_loop.recheck_open(ctx) == [f"pending [{row.id}] on #420"]
    assert triage.open_items(triage.load(ctx.devkit_dir)) == []
    [resolved] = [i for i in triage.load(ctx.devkit_dir) if i.event == triage.RESOLVED_EVENT]
    assert resolved.fields["pr"] == "420" and "#420 (worktree-hazy)" in resolved.fields["note"]


def test_plan_mode_reads_back_and_writes_nothing(ctx, monkeypatch, tmp_path):
    plan = fix_loop.Context(
        *[
            getattr(ctx, f)
            for f in ("root", "projects", "devkit_dir", "ledger_path", "history_path")
        ],
        fix_cycle.PLAN,
        NOW,
    )
    fix_ledger.record(ctx.ledger_path, KEY, "n", NOW)
    path = tree(plan, monkeypatch, blocked="needs a database", friction="no .venv")
    _closed, journal = close(plan)
    assert kinds(journal) == ["fixer-blocked", "reported"]
    assert (path / fix_reports.BLOCKED_FILE).exists() and (
        path / fix_reports.FRICTION_FILE
    ).exists()
    assert "blocked" not in fix_ledger.read_ledger(ctx.ledger_path)[KEY]
    assert fix_loop.record(plan, journal) == [
        "would file: carameli fixer-blocked: carameli agent/x-0919: needs a database",
        "would file: carameli reported: no .venv",
    ]
    assert triage.load(ctx.devkit_dir) == [] and journal.findings == []


def test_record_files_once_and_empties_the_journal(ctx):
    journal = fix_findings.Journal(ctx.devkit_dir)
    journal.add(fix_findings.Finding("ship-failed", "carameli", "agent/x: rejected"))
    assert fix_loop.record(ctx, journal) == ["carameli ship-failed: agent/x: rejected"]
    assert journal.findings == []
    journal.add(fix_findings.Finding("ship-failed", "carameli", "agent/x: rejected"))
    assert fix_loop.record(ctx, journal) == [], "already open"
    assert fix_loop.backlog(ctx) == 1


def test_close_files_and_retires_the_checks_no_fixer_is_sent_at(ctx, monkeypatch):
    stuck = fix_findings.Finding(fix_loop.fix_checks.KIND, "carameli", "levels failed twice")
    asked = []
    monkeypatch.setattr(fix_loop.fix_checks, "findings", lambda *at: asked.append(at) or [stuck])
    monkeypatch.setattr(fix_loop.fix_checks, "retire", lambda *at: asked.append(at) or ["gone"])
    closed, journal = close(ctx)
    assert stuck in journal.findings and "gone" in closed.verified
    assert asked == [(ctx.devkit_dir, ctx.root)] * 2


def test_verify_reopens_what_did_not_land(ctx, monkeypatch):
    monkeypatch.setattr(fix_loop.fix_reports, "read_trees", lambda root, projects: [])
    report = f"{NOW.isoformat()}\tevent=agent-report\tproject=devkit\tmessage=x"
    (ctx.devkit_dir / "logs").mkdir(parents=True)
    (ctx.devkit_dir / "logs" / "harness-events.log").write_text(report + "\n", encoding="utf-8")
    ref = triage.item_id(report)
    triage.resolve([ref], "fixed", pr="agent/x", root=ctx.devkit_dir)
    outcome = fix_loop.fix_verify.Outcome(reopen=[(ref, "closed unmerged")])
    monkeypatch.setattr(fix_loop.fix_verify, "verify", lambda *a, **k: outcome)
    closed, _ = close(ctx)
    assert closed.verified == [f"reopened [{ref}] -- closed unmerged"]
    # Not a `blocked` row: the record read a verdict on the ledger as a stuck session.
    assert closed.lines == []
    assert [i.id for i in triage.open_items(triage.load(ctx.devkit_dir))] == [ref]


def test_verify_retires_what_was_filed_while_the_merged_fix_waited(ctx, monkeypatch):
    """7a94f5bc: the rows `fix_verify` covers are resolved against the merged PR, so the
    backlog step never sees them as a recurrence of the fix that just landed."""
    monkeypatch.setattr(fix_loop.fix_reports, "read_trees", lambda root, projects: [])
    row = f"{NOW.isoformat()}\tevent=fix-pass-finding\tproject=devkit\tdetail=x"
    (ctx.devkit_dir / "logs").mkdir(parents=True)
    (ctx.devkit_dir / "logs" / "harness-events.log").write_text(row + "\n", encoding="utf-8")
    ref = triage.item_id(row)
    outcome = fix_loop.fix_verify.Outcome(covered=[(ref, "filed while #434 waited", "u/434")])
    monkeypatch.setattr(fix_loop.fix_verify, "verify", lambda *a, **k: outcome)
    closed, _ = close(ctx)
    assert f"retired [{ref}] -- filed while #434 waited" in closed.verified
    assert triage.open_items(triage.load(ctx.devkit_dir)) == []
    [resolution] = [i for i in triage.load(ctx.devkit_dir) if i.event == triage.RESOLVED_EVENT]
    assert resolution.fields["pr"] == "u/434"


def test_verify_names_the_merged_pr_that_held_a_fix_its_branch_never_landed(ctx, monkeypatch):
    """950c4a96: the ledger reads the PR that holds the fix, keeping when it was made."""
    monkeypatch.setattr(fix_loop.fix_reports, "read_trees", lambda root, projects: [])
    row = f"{NOW.isoformat()}\tevent=fix-pass-finding\tproject=devkit\tdetail=x"
    (ctx.devkit_dir / "logs").mkdir(parents=True)
    (ctx.devkit_dir / "logs" / "harness-events.log").write_text(row + "\n", encoding="utf-8")
    ref = triage.item_id(row)
    made = (NOW - _dt.timedelta(days=3)).isoformat()
    was = fix_loop.fix_verify.Resolution(ref, made, "agent/x-3", "split by cause")
    fix = fix_loop.fix_verify.Pr(fix_loop.fix_verify.LANDED, NOW.isoformat(), "u/440")
    outcome = fix_loop.fix_verify.Outcome(found=[(was, fix)])
    monkeypatch.setattr(fix_loop.fix_verify, "verify", lambda *a, **k: outcome)
    closed, _ = close(ctx)
    assert f"settled [{ref}] on u/440 -- agent/x-3 never landed it" in closed.verified
    [resolution] = [i for i in triage.load(ctx.devkit_dir) if i.event == triage.RESOLVED_EVENT]
    assert resolution.fields["pr"] == "u/440"
    assert resolution.fields["note"].startswith("split by cause -- merged as u/440")
    assert triage.resolved_at(resolution) == made


def test_a_friction_row_todays_detectors_would_not_file_is_retired(ctx, monkeypatch):
    """d677ea57: once a detector's fix merges, its open rows retire themselves on the next
    pass, with the reason, instead of waiting for a sweep to re-prove each one."""
    monkeypatch.setattr(fix_loop.fix_reports, "read_trees", lambda root, projects: [])
    row = f"{NOW.isoformat()}\tevent=session-friction\tproject=devkit\tdetail=poll: x"
    (ctx.devkit_dir / "logs").mkdir(parents=True)
    (ctx.devkit_dir / "logs" / "harness-events.log").write_text(row + "\n", encoding="utf-8")
    ref = triage.item_id(row)
    monkeypatch.setattr(fix_loop.session_friction, "outdated", lambda items: [(ref, "gone")])
    closed, _ = close(ctx)
    assert f"retired [{ref}] -- gone" in closed.verified
    assert triage.open_items(triage.load(ctx.devkit_dir)) == []


def test_a_fix_not_merged_yet_is_in_flight_off_the_cache_verify_keeps(ctx, monkeypatch):
    """What the pass hands the backlog step, so a group waiting on a merge sends nothing."""
    monkeypatch.setattr(fix_loop.fix_reports, "read_trees", lambda root, projects: [])
    report = f"{NOW.isoformat()}\tevent=agent-report\tproject=devkit\tmessage=x"
    (ctx.devkit_dir / "logs").mkdir(parents=True)
    (ctx.devkit_dir / "logs" / "harness-events.log").write_text(report + "\n", encoding="utf-8")
    ref = triage.item_id(report)
    triage.resolve([ref], "fixed", pr="410", root=ctx.devkit_dir)
    assert fix_loop.in_flight(ctx) == {ref: "410"}
    assert close(ctx)[0].in_flight == {ref: "410"}, "read back for the backlog step"
    cache = ctx.ledger_path.parent / fix_loop.fix_verify.CACHE_NAME
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(f'["{ref}"]', encoding="utf-8")
    assert fix_loop.in_flight(ctx) == {}, "merged: settled in the cache"


def test_a_step_that_raises_costs_that_step_only(ctx, monkeypatch):
    monkeypatch.setattr(fix_loop.fix_reports, "read_trees", lambda root, projects: [])

    def broken(*_a, **_k):
        raise OSError("transcripts unreadable")

    monkeypatch.setattr(fix_loop.session_friction, "harvest", broken)
    history = [
        {
            "when": (NOW - _dt.timedelta(days=2)).isoformat(),
            "waiting": {"carameli #8": "held until x"},
        }
    ]
    monkeypatch.setattr(
        fix_loop.fix_stall,
        "read_history",
        lambda _p: [*history, {**history[0], "when": NOW.isoformat()}],
    )
    _, journal = close(ctx)
    assert kinds(journal) == ["pass-step-crashed", "stalled"]
    assert journal.crashed == ["harvest"]


def test_a_plan_harvest_reads_from_the_real_cursor_and_leaves_it_where_it_was(ctx, monkeypatch):
    """A plan pass harvested from an empty cursor, so every rehearsal listed the whole
    three-day window -- 17 "would file" lines, nearly all filed and resolved hours before
    -- and the supervisor's "is any filed line noise?" had nothing it could read."""
    cursor = ctx.ledger_path.parent / fix_loop.session_friction.CURSOR_NAME
    cursor.parent.mkdir(parents=True, exist_ok=True)
    cursor.write_text('{"t.jsonl": {"offset": 40, "line": 3, "cwd": "x"}}\n', encoding="utf-8")
    seen = []

    def harvest(root, path, now):
        seen.append(path.read_text(encoding="utf-8"))
        path.write_text("{}\n", encoding="utf-8")  # a harvest moves the cursor it is given
        return []

    monkeypatch.setattr(fix_loop.session_friction, "harvest", harvest)
    plan = fix_loop.Context(
        *[getattr(ctx, n) for n in ("root", "projects", "devkit_dir")],
        ctx.ledger_path,
        ctx.history_path,
        fix_cycle.PLAN,
        NOW,
    )
    assert fix_loop._harvest(plan, cursor) == []
    assert seen == ['{"t.jsonl": {"offset": 40, "line": 3, "cwd": "x"}}\n']
    assert cursor.read_text(encoding="utf-8").startswith('{"t.jsonl"'), "the cursor did not move"


def _job(name: str, result: int, ran: _dt.datetime) -> fix_loop.schedule_health.Job:
    later = ran + _dt.timedelta(minutes=15)
    return fix_loop.schedule_health.Job(
        name, True, result, ran.replace(tzinfo=None), later.replace(tzinfo=None)
    )


def test_a_failing_scheduled_job_is_filed_whatever_wraps_it(ctx):
    """Only `log-wrap.py --always` jobs filed their failures, and eight of twelve ran
    bare: reconcile exited 1 every 15 minutes over four undeletable husks and six
    stranded boxes, and no pass ever saw it (2026-09-27)."""
    ran = NOW - _dt.timedelta(minutes=5)
    [found] = fix_loop.job_findings(ctx, [_job("devkit-worktree-reconcile", 1, ran)])
    assert (found.kind, found.project) == (fix_loop.JOB_KIND, "devkit")
    assert found.detail == "devkit-worktree-reconcile: last run failed (exit 1)", "no time in it"
    assert found.evidence == "", "no reconcile.log was written, so none is cited"
    healthy = _job("devkit-worktree-reconcile", 0, ran)
    assert fix_loop.job_findings(ctx, [healthy]) == []


def test_a_fire_skipped_in_the_catch_up_after_a_boot_is_not_filed(ctx, monkeypatch):
    """061e40de and two more: one boot's catch-up, filed as three overlapping jobs.

    Not `devkit-fix-pass`: its overlaps are expected (`OVERLAP_EXPECTED`), however long
    the machine has been up."""
    overlap = fix_loop.schedule_health.SCHED_REFUSED_ALREADY_RUNNING
    ran = NOW - _dt.timedelta(minutes=5)
    skipped = _job("devkit-worktree-reconcile", overlap, ran)
    up = ran.replace(tzinfo=None) - _dt.timedelta(minutes=12)
    monkeypatch.setattr(fix_loop.schedule_health, "awake_local", lambda now=None: up)
    assert fix_loop.job_findings(ctx, [skipped]) == []
    long_up = up - _dt.timedelta(hours=3)
    monkeypatch.setattr(fix_loop.schedule_health, "awake_local", lambda now=None: long_up)
    [found] = fix_loop.job_findings(ctx, [skipped])
    assert "overlapping" in found.command


def test_a_task_a_project_claims_is_filed_against_that_project(ctx):
    """`SeaweedFS data-lake pool` was disabled for three weeks and no pass filed it: it was
    not a `devkit-` job, nor a collector's, so nothing asked the scheduler about it."""
    ran = NOW - _dt.timedelta(minutes=5)
    seaweed = _job("SeaweedFS data-lake pool", 267014, ran)
    owners = {"SeaweedFS data-lake pool": "data-lake"}
    [found] = fix_loop.job_findings(ctx, [seaweed], owners=owners)
    assert (found.kind, found.project) == (fix_loop.JOB_KIND, "data-lake")
    assert found.detail.startswith("SeaweedFS data-lake pool: ")


def test_a_disabled_claimed_task_awaits_a_person_and_a_devkit_job_does_not(ctx):
    """68385718: the pool's task sat disabled and each pass sent a fixer, whose
    `schtasks /Change /ENABLE` was "Access is denied" -- and whether it should run at all
    is its project's choice, which devkit has no ledger of."""
    ran = NOW - _dt.timedelta(minutes=5)
    pool = dataclasses.replace(_job("SeaweedFS data-lake pool", 267014, ran), enabled=False)
    own = dataclasses.replace(_job("devkit-worktree-reconcile", 0, ran), enabled=False)
    owners = {"SeaweedFS data-lake pool": "data-lake"}
    found = {f.project: f for f in fix_loop.job_findings(ctx, [pool, own], owners=owners)}
    claimed = fix_loop.triage.Item("", fix_loop.JOB_KIND, {"detail": found["data-lake"].detail})
    assert fix_loop.triage.person_step(claimed).startswith("re-enable it if it should run")
    assert found["devkit"].detail == "devkit-worktree-reconcile: disabled", "a fixer's to fix"
    step = fix_loop.claimed_disabled("Pool")
    assert step.startswith("Pool: disabled -- ") and '/TN "Pool" /ENABLE' in step


def test_a_job_stood_down_past_the_limit_is_filed_for_devkit(ctx, monkeypatch):
    """2026-12-21: `devkit-worktree-reconcile` stood down on desktop-900mt6f since
    2026-11-30 while its fix pass cut adoption boxes only that job reaps."""
    ran = NOW - _dt.timedelta(minutes=5)
    own = dataclasses.replace(_job("devkit-worktree-reconcile", 0, ran), enabled=False)
    since = _dt.datetime(2026, 1, 1, tzinfo=_dt.UTC)
    monkeypatch.setattr(
        fix_loop.schedule_health, "stood_down", lambda *a, **k: frozenset({own.name})
    )
    monkeypatch.setattr(
        fix_loop.schedule_health, "stood_down_overdue", lambda *a, **k: {own.name: since}
    )
    [found] = fix_loop.job_findings(ctx, [own])
    assert found.project == fix_loop.fix_cycle.DEVKIT
    assert found.detail == own.name + fix_loop.schedule_health.STOOD_DOWN_TOO_LONG
    assert "--on --job devkit-worktree-reconcile" in found.command


def test_a_live_pass_asks_the_scheduler_about_every_claimed_task(ctx, monkeypatch):
    asked: list[frozenset[str]] = []
    monkeypatch.setattr(
        fix_loop.schedule_health,
        "query",
        lambda *a, also=frozenset(), **k: asked.append(also) or [],
    )
    monkeypatch.setattr(
        fix_loop.collectors, "scheduled_tasks", lambda *a, **k: {"scraper": "x.log"}
    )
    monkeypatch.setattr(
        fix_loop.project_tasks, "declared", lambda root, projects: {"Pool": "data-lake"}
    )
    fix_loop.job_findings(ctx)
    assert asked == [frozenset({"Pool", "scraper"})]


def test_a_hand_made_task_no_project_claims_is_a_devkit_finding(ctx, monkeypatch):
    [found] = fix_loop.job_findings(ctx, [], unowned=["D2R Net Logger"])
    assert (found.kind, found.project) == (fix_loop.UNOWNED_KIND, "devkit")
    assert found.detail == f"D2R Net Logger: {fix_loop.UNOWNED}", "stable across recurrences"
    seen: list[set[str]] = []
    monkeypatch.setattr(
        fix_loop.project_tasks,
        "unowned_on_machine",
        lambda claimed: seen.append(set(claimed)) or [],
    )
    monkeypatch.setattr(fix_loop.project_tasks, "declared", lambda root, projects: {"Pool": "x"})
    assert fix_loop.job_findings(ctx) == []
    assert seen == [{"Pool"}], "a claimed task is never asked about as unowned"


def test_unowned_findings_files_one_devkit_finding_per_task():
    found = fix_loop.unowned_findings(["A", "B"], {})
    assert [(f.kind, f.project, f.detail) for f in found] == [
        (fix_loop.UNOWNED_KIND, "devkit", f"A: {fix_loop.UNOWNED}"),
        (fix_loop.UNOWNED_KIND, "devkit", f"B: {fix_loop.UNOWNED}"),
    ]
    assert fix_loop.unowned_findings([]) == []


def test_an_unowned_finding_names_what_the_task_runs(monkeypatch):
    """d8acaabd: the row named only the task, and finding its script took a sweep a
    `Get-ScheduledTask` and a grep of every transcript."""
    runs = {"Monitor Idle Off": r"powershell.exe -File C:\ProgramData\monitor-idle\off.ps1"}
    [named, bare] = fix_loop.unowned_findings(["Monitor Idle Off", "B"], runs)
    assert named.command == f"project_tasks.py -- runs: {runs['Monitor Idle Off']}"
    assert named.detail == f"Monitor Idle Off: {fix_loop.UNOWNED}", "the signature is unchanged"
    assert bare.command == "project_tasks.py", "a task the scheduler no longer lists"


def test_a_probes_task_gone_by_the_next_pass_is_never_filed(ctx, monkeypatch):
    """7a8c24e5, d5f3dc33, bd0708bd: a QA of the detector registered three tasks for
    seconds, shaped to be called unowned; a pass listed them just then and filed all
    three, with nothing to say they ran because they were already gone."""
    listed = ["qa-1404-gone", "Stray"]
    monkeypatch.setattr(fix_loop.project_tasks, "personal", lambda root: frozenset())
    monkeypatch.setattr(fix_loop.project_tasks, "unowned_on_machine", lambda claimed: list(listed))
    monkeypatch.setattr(fix_loop.project_tasks, "declared_remotely", lambda remote: {})
    monkeypatch.setattr(fix_loop.project_tasks, "actions_on_machine", lambda: {"Stray": "x.exe"})
    assert fix_loop.unowned_here(ctx, {}) == ([], {}), "one sighting files nothing"
    listed.remove("qa-1404-gone")
    after = _dt.timedelta(seconds=fix_loop.project_tasks.UNOWNED_AFTER)
    later = dataclasses.replace(ctx, now=ctx.now + after)
    assert fix_loop.unowned_here(later, {}) == (["Stray"], {"Stray": "x.exe"})


def test_unowned_here_asks_what_a_task_runs_only_when_one_is_unowned(ctx, monkeypatch):
    monkeypatch.setattr(fix_loop.project_tasks, "UNOWNED_AFTER", 0)
    monkeypatch.setattr(fix_loop.project_tasks, "personal", lambda root: frozenset({"Mine"}))
    asked: list[set[str]] = []
    monkeypatch.setattr(
        fix_loop.project_tasks,
        "unowned_on_machine",
        lambda claimed: asked.append(set(claimed)) or ["Monitor Idle Off"],
    )
    monkeypatch.setattr(fix_loop.project_tasks, "actions_on_machine", lambda: {"x": "y"})
    assert fix_loop.unowned_here(ctx, {"Pool": "p"}) == (["Monitor Idle Off"], {"x": "y"})
    assert asked == [{"Pool", "Mine"}]
    monkeypatch.setattr(fix_loop.project_tasks, "unowned_on_machine", lambda claimed: [])
    monkeypatch.setattr(fix_loop.project_tasks, "actions_on_machine", lambda: 1 / 0)
    monkeypatch.setattr(fix_loop.project_tasks, "declared_remotely", lambda remote: 1 / 0)
    assert fix_loop.unowned_here(ctx, {}) == ([], {}), "no task, no scheduler or GitHub query"


def test_a_task_a_project_with_no_checkout_here_claims_is_not_unowned(ctx, monkeypatch):
    """5782fe75, c58105a0: alex-pc carries neither data-lake nor offline-ai, and runs a
    task of each; both projects claim theirs on their default branch."""
    monkeypatch.setattr(fix_loop.project_tasks, "UNOWNED_AFTER", 0)
    monkeypatch.setattr(fix_loop.project_tasks, "personal", lambda root: frozenset())
    monkeypatch.setattr(
        fix_loop.project_tasks,
        "unowned_on_machine",
        lambda claimed: ["SeaweedFS data-lake pool", "offline-ai-router", "Stray"],
    )
    monkeypatch.setattr(fix_loop.fix_verify, "elsewhere", lambda d: {"data-lake": "o/data-lake"})
    monkeypatch.setattr(
        fix_loop.project_tasks,
        "declared_remotely",
        lambda remote: (
            {"SeaweedFS data-lake pool": "data-lake", "offline-ai-router": "offline-ai"}
            if remote == {"data-lake": "o/data-lake"}
            else {}
        ),
    )
    monkeypatch.setattr(fix_loop.project_tasks, "actions_on_machine", lambda: {})
    assert fix_loop.unowned_here(ctx, {}) == (["Stray"], {})


def test_no_task_is_unowned_while_github_cannot_answer_for_a_project(ctx, monkeypatch):
    """830c2de3, e4b99995: a pass whose `gh` failed filed both tasks as nobody's."""
    monkeypatch.setattr(fix_loop.project_tasks, "UNOWNED_AFTER", 0)
    monkeypatch.setattr(fix_loop.project_tasks, "personal", lambda root: frozenset())
    monkeypatch.setattr(
        fix_loop.project_tasks, "unowned_on_machine", lambda claimed: ["SeaweedFS data-lake pool"]
    )
    monkeypatch.setattr(fix_loop.fix_verify, "elsewhere", lambda d: {"data-lake": "o/data-lake"})
    monkeypatch.setattr(fix_loop.project_tasks, "declared_remotely", lambda remote: None)
    monkeypatch.setattr(fix_loop.project_tasks, "actions_on_machine", lambda: 1 / 0)
    assert fix_loop.unowned_here(ctx, {}) == ([], {})


def test_a_job_failure_names_the_failing_runs_kept_copy_as_its_evidence(ctx):
    """3a8c74a3 named `reconcile.log`, which the next clean pass rewrote before any
    sweep read it; the run's `.failed.log` copy is what survives."""
    ran = _dt.datetime.now() - _dt.timedelta(minutes=5)
    kept = ctx.devkit_dir / "logs" / "reconcile.failed.log"
    kept.parent.mkdir(parents=True)
    kept.write_text("# exit=1\n", encoding="utf-8")
    job = fix_loop.schedule_health.Job("devkit-worktree-reconcile", True, 1, ran, None)
    [found] = fix_loop.job_findings(ctx, [job])
    assert "reconcile.failed" in Path(found.evidence).name
    assert Path(found.evidence).read_text(encoding="utf-8") == "# exit=1\n"


def _overlapped(ctx, tasks, ran):
    job = fix_loop.schedule_health.Job(
        "social-scraper", True, fix_loop.schedule_health.SCHED_REFUSED_ALREADY_RUNNING, ran, None
    )
    [found] = fix_loop.job_findings(ctx, [job], tasks=tasks)
    return found


def test_a_job_findings_evidence_is_a_copy_the_next_run_cannot_overwrite(ctx):
    """631737a8 cited `logs/collector-social-scraper.log`, which every half-hourly run
    rewrites: by triage it held a later, passing run and nothing of the overlap."""
    tasks = {"social-scraper": "logs/collector-social-scraper.log"}
    log = ctx.devkit_dir / tasks["social-scraper"]
    log.parent.mkdir(parents=True)
    log.write_text("13:00 run: 54 min, outlived the 13:30 fire\n", encoding="utf-8")
    found = _overlapped(ctx, tasks, _dt.datetime.now() - _dt.timedelta(minutes=5))
    log.write_text("14:00 run: passed\n", encoding="utf-8")
    assert Path(found.evidence) != log
    assert "outlived the 13:30 fire" in Path(found.evidence).read_text(encoding="utf-8")


def test_an_artifact_older_than_the_reported_run_is_not_cited_as_its_evidence(ctx):
    """631737a8 was filed two minutes after the skipped 13:30 fire, while the 13:00 run
    that overlapped it was still going: the log on disk was the 12:30 run's."""
    tasks = {"social-scraper": "logs/collector-social-scraper.log"}
    log = ctx.devkit_dir / tasks["social-scraper"]
    log.parent.mkdir(parents=True)
    log.write_text("12:30 run: passed\n", encoding="utf-8")
    found = _overlapped(ctx, tasks, _dt.datetime.now() + _dt.timedelta(minutes=1))
    assert found.evidence == ""
    assert "before this run" in found.command


def test_devkit_fixes_are_the_open_prs_and_those_merged_inside_the_hold(ctx):
    """f9ebcfd4: a merged fix still holds the consumer failures it names until adoption
    carries it there; one merged before the hold, or closed unmerged, holds nothing."""
    merged = (NOW - _dt.timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    stale = (NOW - fix_loop.MERGED_FIX_HOLDS - _dt.timedelta(minutes=1)).isoformat()
    rows = [
        {"number": 490, "body": "open", "state": "OPEN", "mergedAt": None},
        {"number": 483, "body": "merged", "state": "MERGED", "mergedAt": merged},
        {"number": 470, "body": "old", "state": "MERGED", "mergedAt": stale},
        {"number": 480, "body": "closed", "state": "CLOSED", "mergedAt": None},
        {"number": "x", "body": "malformed", "state": "OPEN"},
    ]
    asked: list[tuple[str, ...]] = []

    def gh_for(_root):
        def gh(*args):
            asked.append(args)
            return subprocess.CompletedProcess(args, 0, fix_loop.json.dumps(rows), "")

        return gh

    assert REAL_DEVKIT_FIXES(ctx, gh_for) == ((490, "open"), (483, "merged"))
    assert "--state" in asked[0] and "all" in asked[0]


def test_devkit_fixes_holds_nothing_when_gh_cannot_say(ctx):
    def failing(_root):
        return lambda *a: subprocess.CompletedProcess(a, 1, "", "gh: not logged in")

    def garbled(_root):
        return lambda *a: subprocess.CompletedProcess(a, 0, "{not json", "")

    assert REAL_DEVKIT_FIXES(ctx, failing) == ()
    assert REAL_DEVKIT_FIXES(ctx, garbled) == ()


def test_a_job_failures_command_reads_the_checkout_the_evidence_names(ctx, monkeypatch, tmp_path):
    """104d356c: a pass run from a supervisor's tree filed "no logs/reconcile.log" beside
    evidence naming the checkout's kept copy, because the hint stat'ed the tree's own
    empty `logs/`. Both halves read `ctx.devkit_dir`."""
    monkeypatch.setattr(fix_loop.schedule_health, "REPO_ROOT", tmp_path / "a-tree")
    ran = _dt.datetime.now() - _dt.timedelta(minutes=5)
    kept = ctx.devkit_dir / "logs" / "reconcile.failed.log"
    kept.parent.mkdir(parents=True)
    kept.write_text("# exit=1\n", encoding="utf-8")
    job = fix_loop.schedule_health.Job("devkit-worktree-reconcile", True, 1, ran, None)
    [found] = fix_loop.job_findings(ctx, [job])
    assert found.command.endswith("see logs/reconcile.failed.log"), found.command


def test_a_job_failure_resolved_after_that_run_is_not_filed_again_until_it_recurs(ctx):
    """The scheduler repeats a daily job's last result for a day after its fix lands; a
    group resolved since that run is not reopened by the same run, only by a later one."""
    ran = NOW - _dt.timedelta(hours=3)
    job = _job("devkit-installers", 2, ran)
    [found] = fix_loop.job_findings(ctx, [job])
    fix_findings.record_all([found], [], ctx.devkit_dir)
    [item] = triage.open_items(triage.load(ctx.devkit_dir))
    triage.resolve([item.id], "fixed", root=ctx.devkit_dir)
    assert fix_loop.job_findings(ctx, [job]) == [], "resolved after the run it reports"
    again = _job("devkit-installers", 2, _dt.datetime.now(_dt.UTC) + _dt.timedelta(days=1))
    assert len(fix_loop.job_findings(ctx, [again])) == 1, "it failed again after the fix"


def _resolved_job(ctx) -> tuple[fix_loop.schedule_health.Job, float]:
    """A `devkit-reap-stale` failure filed and resolved, then failing again a minute
    after the resolution; with the resolution's POSIX time."""
    [found] = fix_loop.job_findings(ctx, [_job("devkit-reap-stale", 2, NOW)])
    fix_findings.record_all([found], [], ctx.devkit_dir)
    [item] = triage.open_items(triage.load(ctx.devkit_dir))
    triage.resolve([item.id], "kept the tree whole", root=ctx.devkit_dir)
    [made] = [i for i in triage.load(ctx.devkit_dir) if i.event == triage.RESOLVED_EVENT]
    ran = _dt.datetime.now() + _dt.timedelta(minutes=1)  # the scheduler's local time
    return fix_loop.schedule_health.Job("devkit-reap-stale", True, 2, ran, None), (
        _dt.datetime.fromisoformat(made.stamp).timestamp()
    )


def _git_at(ran: float, head: float, asked: list[str], code: int = 0, stderr: str = ""):
    """A git whose checkout ran a commit made at `ran` and now has one made at `head`."""

    def git(argv, **_):
        asked.append(argv[-1])
        when = head if argv[-1] == "HEAD" else ran
        return subprocess.CompletedProcess(argv, code, f"{when:.0f}\n", stderr)

    return git


def test_a_job_run_on_code_older_than_its_fix_does_not_reopen_it(ctx):
    """cda106d0: reap-stale fired at 19:00:00 and the checkout fast-forwarded onto the
    merged fix at 19:00:02, so the run that predated the fix was filed as the fix not
    holding. The run's code is the checkout's HEAD at the run's start, off its reflog."""
    job, made = _resolved_job(ctx)
    asked: list[str] = []
    git = _git_at(made - 600, made + 60, asked)
    assert fix_loop.job_findings(ctx, [job], git) == [], "the next run tests the fix"
    since = job.last_run.astimezone(_dt.UTC).strftime("%Y-%m-%d %H:%M:%S +0000")
    assert f"HEAD@{{{since}}}" in asked, asked


@pytest.mark.parametrize(
    ("ran", "head", "code", "stderr", "why"),
    [
        (60, 120, 0, "", "the run had the fix and failed anyway"),
        (-600, -300, 0, "", "the checkout never moved past the fix: nothing newer will run"),
        (-600, 60, 128, "fatal: not a git repository", "git cannot say"),
        (-600, 60, 0, "warning: log for 'HEAD' only goes back to Tue", "reflog too short"),
    ],
)
def test_a_job_run_that_could_have_held_its_fix_is_filed(ctx, ran, head, code, stderr, why):
    job, made = _resolved_job(ctx)
    git = _git_at(made + ran, made + head, [], code, stderr)
    assert len(fix_loop.job_findings(ctx, [job], git)) == 1, why


SCRAPER_TASKS = {"social-scraper": "logs/collector-social-scraper.log"}


def _overlap_after_fix(ctx) -> tuple[fix_loop.schedule_health.Job, float, Path]:
    """social-scraper's overlap filed and resolved, then its fire skipped again 40 min
    after the resolution; with the resolution's POSIX time and where a fire records its
    start, which nothing has written yet."""
    found = _overlapped(ctx, SCRAPER_TASKS, _dt.datetime.now() - _dt.timedelta(hours=2))
    fix_findings.record_all([found], [], ctx.devkit_dir)
    [item] = triage.open_items(triage.load(ctx.devkit_dir))
    triage.resolve([item.id], "ended a stuck scrape at its hard deadline", root=ctx.devkit_dir)
    [made] = [i for i in triage.load(ctx.devkit_dir) if i.event == triage.RESOLVED_EVENT]
    skipped = _dt.datetime.now() + _dt.timedelta(minutes=40)  # the scheduler's local time
    job = fix_loop.schedule_health.Job(
        "social-scraper", True, fix_loop.schedule_health.SCHED_REFUSED_ALREADY_RUNNING, skipped
    )
    marker = ctx.devkit_dir / fix_loop.collector_tasks.start_path("social-scraper")
    marker.parent.mkdir(parents=True, exist_ok=True)
    return job, _dt.datetime.fromisoformat(made.stamp).timestamp(), marker


def test_an_overlap_behind_a_run_begun_before_the_fix_is_judged_by_that_runs_start(ctx):
    """4933b284: social-scraper's 17:00 fire was skipped behind the 16:30 run, which began
    four minutes before the hard-deadline fix merged into social-scraper. The pass asked
    devkit's reflog about 17:00 and filed the fix as not holding. The run that overlapped
    ran the project's code, as it stood when that run began."""
    job, made, marker = _overlap_after_fix(ctx)
    began = job.last_run - _dt.timedelta(minutes=30)  # after the resolution, before the skip
    marker.write_text(began.astimezone().isoformat(), encoding="utf-8")
    asked: list[list[str]] = []

    def git(argv, **_):
        asked.append(argv)
        when = made + 60 if argv[-1] == "HEAD" else made - 600
        return subprocess.CompletedProcess(argv, 0, f"{when:.0f}\n", "")

    assert fix_loop.job_findings(ctx, [job], git, SCRAPER_TASKS) == [], "the next run tests it"
    since = began.astimezone(_dt.UTC).strftime("%Y-%m-%d %H:%M:%S +0000")
    checkout = str(ctx.root / "social-scraper")
    assert asked[0] == ["git", "-C", checkout, "log", "-1", "--format=%ct", f"HEAD@{{{since}}}"]


@pytest.mark.parametrize("began", [None, 1], ids=["no start recorded", "recorded after the skip"])
def test_an_overlap_with_no_earlier_recorded_start_is_judged_by_the_skipped_fire(ctx, began):
    """No start -- a fire from before `collectors.py` recorded one -- or one no earlier
    than the skip, which cannot be the run that held the task: the skip's own time."""
    job, made, marker = _overlap_after_fix(ctx)
    if began is not None:
        marker.write_text(
            (job.last_run + _dt.timedelta(minutes=began)).astimezone().isoformat(), "utf-8"
        )
    asked: list[str] = []
    found = fix_loop.job_findings(ctx, [job], _git_at(made + 60, made + 120, asked), SCRAPER_TASKS)
    assert len(found) == 1, "the run had the fix and overlapped anyway"
    since = job.last_run.astimezone(_dt.UTC).strftime("%Y-%m-%d %H:%M:%S +0000")
    assert asked[0] == f"HEAD@{{{since}}}"


def _own_refused_fire(ctx, minutes_before_the_pass: int) -> fix_loop.schedule_health.Job:
    """The pass's own task, refused at a fire that many minutes before this pass began."""
    fire = ctx.now.astimezone() - _dt.timedelta(minutes=minutes_before_the_pass)
    return fix_loop.schedule_health.Job(
        fix_loop.OWN_TASK,
        True,
        fix_loop.schedule_health.SCHED_REFUSED_ALREADY_RUNNING,
        fire.replace(tzinfo=None),
        (fire + _dt.timedelta(minutes=30)).replace(tzinfo=None),
    )


def test_a_pass_does_not_report_the_fire_it_is_running_under(ctx):
    """c4192c14: the pass begun at 22:00:58 read its own task as overlapped at 22:00, and
    its own unfinished record as an earlier run's."""
    assert fix_loop.job_findings(ctx, [_own_refused_fire(ctx, 1)], tasks={}) == []


def test_a_pass_started_by_the_trigger_does_not_report_the_clock_fire_it_met(ctx):
    """Begun five minutes before the refused fire, which a triggered pass does any day."""
    assert fix_loop.job_findings(ctx, [_own_refused_fire(ctx, -5)], tasks={}) == []


def test_a_job_failure_never_resolved_asks_git_nothing(ctx):
    asked: list[str] = []
    job = _job("devkit-reap-stale", 2, NOW)
    assert len(fix_loop.job_findings(ctx, [job], _git_at(0, 0, asked))) == 1
    assert asked == []


def _wrapped_failure(ctx, said: str, **fields: str) -> str:
    """A `log-wrap.py --always` row for a failed Reap Stale run; returns its id."""
    row = {"project": "devkit", "message": "unattended task 'Scheduled: Reap Stale' failed"}
    row |= {"cause": "error: the process table could not be read", "said": said, **fields}
    triage.harness_events.record(fix_loop.FAILED_RUN_EVENT, tuple(row.items()), root=ctx.devkit_dir)
    [item] = [i for i in triage.load(ctx.devkit_dir) if i.fields.get("said") == said]
    return item.id


def _resolved_then_failed(ctx, **fields: str) -> tuple[str, float]:
    """A wrapped failure resolved against a branch, then a second one of its group;
    with the second's id and, as a POSIX time, when that branch's PR merged: an hour
    after the resolution."""
    first = _wrapped_failure(ctx, "first")
    triage.resolve([first], "gave the table read room", pr="agent/x", root=ctx.devkit_dir)
    [made] = [i for i in triage.load(ctx.devkit_dir) if i.event == triage.RESOLVED_EVENT]
    merged = _dt.datetime.fromisoformat(made.stamp) + _dt.timedelta(hours=1)
    return _wrapped_failure(ctx, "again", **fields), merged.timestamp()


def _merged_at(when: float | None, asked: list[tuple[str, str]] | None = None):
    """A `fix_verify.Lookup` whose one PR merged at `when`, or is still open at None."""

    def lookup(project, what):
        (asked if asked is not None else []).append((project, what))
        if when is None:
            return [fix_loop.fix_verify.Pr("OPEN")]
        stamp = _dt.datetime.fromtimestamp(when, _dt.UTC).isoformat()
        return [fix_loop.fix_verify.Pr("MERGED", stamp, "https://github.com/o/devkit/pull/9")]

    return lookup


def test_a_wrapped_run_on_code_older_than_its_fix_is_retired_against_that_fix(ctx):
    """6a65dbe7: reap-stale failed at 19:17 and the checkout fast-forwarded onto the fix,
    merged at 19:04, only at 19:18. The wrapper filed the row itself, so `job_findings`'
    check never saw it and the group read "RECURRED ... that fix did not hold". The code
    that ran was committed *after* the resolution (#565 merged between), so the bound is
    the merge. Retired against the fix's own PR, made when the fix was, so `fix_verify`
    lands or reopens it with that fix."""
    again, merged = _resolved_then_failed(ctx)
    asked: list[str] = []
    looked: list[tuple[str, str]] = []
    git = _git_at(merged - 1800, merged, asked)
    [line] = fix_loop._predates_fix(ctx, git, _merged_at(merged, looked))
    assert again in line, line
    assert looked == [("", "agent/x")]
    items = triage.load(ctx.devkit_dir)
    assert triage.open_items(items) == []
    [mine] = [i for i in items if i.fields.get("ref") == again]
    assert mine.fields["pr"] == "agent/x"
    assert triage.resolved_at(mine) == triage.resolved_at(
        next(i for i in items if i.event == triage.RESOLVED_EVENT)
    )
    assert any(rev.startswith("HEAD@{") for rev in asked), asked


@pytest.mark.parametrize(
    ("ran", "head", "fields", "why"),
    [
        (0, 60, {}, "the run had the merge and failed anyway"),
        (-600, -300, {}, "the checkout never moved onto the merge"),
        (-600, 60, {"host": "the-laptop"}, "another machine's checkout ran it"),
        (-600, 60, {"project": "carameli"}, "a project's own task ran it"),
    ],
)
def test_a_wrapped_run_that_could_have_held_its_fix_stays_open(ctx, ran, head, fields, why):
    again, merged = _resolved_then_failed(ctx, **fields)
    git = _git_at(merged + ran, merged + head, [])
    assert fix_loop._predates_fix(ctx, git, _merged_at(merged)) == [], why
    assert [i.id for i in triage.open_items(triage.load(ctx.devkit_dir))] == [again], why


def test_a_fix_github_cannot_answer_about_retires_nothing(ctx):
    """An unanswered lookup (`fix_verify.Unanswered`) is no merge, and no crash."""
    again, merged = _resolved_then_failed(ctx)

    def unanswered(*_):
        raise fix_loop.fix_verify.Unanswered

    git = _git_at(merged - 1800, merged, [])
    assert fix_loop._predates_fix(ctx, git, unanswered) == []
    assert [i.id for i in triage.open_items(triage.load(ctx.devkit_dir))] == [again]


def test_a_wrapped_run_whose_fix_has_not_merged_asks_git_nothing(ctx):
    """In flight, the group is `pending_groups`' to hold, not a run to excuse."""
    _resolved_then_failed(ctx)
    asked: list[str] = []
    assert fix_loop._predates_fix(ctx, _git_at(0, 0, asked), _merged_at(None)) == []
    assert asked == []


def _fixed_on_a_peer(ctx, detail: tuple[str, str]) -> str:
    """Mirror a silent peer's finding, which its shard alone holds; returns this PC's
    ledger line resolving it against `agent/x` an hour before NOW."""
    row = triage.harness_events.event_line(
        (NOW - _dt.timedelta(hours=2)).isoformat(),
        fix_findings.FINDING,
        (("project", "devkit"), detail),
    )
    where = ctx.devkit_dir / triage.PEERS_DIR
    where.mkdir(parents=True)
    (where / "harness-events-pc-b.log").write_text(row + "\n", encoding="utf-8")
    (where / triage.DRAINS).write_text('{"harness-events-pc-b.log": false}', encoding="utf-8")
    fixed = (NOW - _dt.timedelta(hours=1)).isoformat()
    return f"{fixed}\tevent=triage-resolved\tref={triage.item_id(row)}\tpr=agent/x\tnote=fixed"


def test_a_row_from_before_a_fix_recorded_on_a_peers_row_is_retired(ctx, monkeypatch):
    """b4ca7009, 9b3bc281: #1073's resolutions named the peers' rows of the same two
    groups, so this PC's rows, filed by code from before that merge, read as a fix that
    did not hold and a session was sent at them."""
    detail = ("detail", "scheduled-job: devkit-elevated: a run was still going")
    fixed = _fixed_on_a_peer(ctx, detail)
    filed = (NOW - _dt.timedelta(minutes=50)).isoformat()
    fields = (("project", "devkit"), detail)
    stale = triage.harness_events.event_line(filed, fix_findings.FINDING, fields)
    seed(ctx, fixed, stale)
    merged = _merged_at((NOW - _dt.timedelta(minutes=40)).timestamp())
    monkeypatch.setattr(fix_loop.fix_verify, "verify", REAL_VERIFY)
    monkeypatch.setattr(fix_loop.fix_verify, "gh_lookup", lambda *a, **k: merged)
    [line] = fix_loop._verify(ctx)
    assert line.startswith(f"retired [{triage.item_id(stale)}]"), line
    assert triage.open_items(triage.load(ctx.devkit_dir, peers=True)) == []


def test_history_links_a_fix_made_on_a_peers_row_to_its_group(ctx):
    seed(ctx, _fixed_on_a_peer(ctx, ("detail", "x")))
    items = fix_loop._history(ctx)
    [group] = {item.signature for item in items if item.event == fix_findings.FINDING}
    fix = fix_loop._standing_fix(group, items)
    assert fix is not None and fix.fields["pr"] == "agent/x"


def test_a_wrapped_failure_never_resolved_asks_nothing(ctx):
    _wrapped_failure(ctx, "only")
    asked: list[str] = []
    looked: list[tuple[str, str]] = []
    assert fix_loop._predates_fix(ctx, _git_at(0, 0, asked), _merged_at(0, looked)) == []
    assert asked == looked == []


def test_a_failing_scheduled_collector_is_asked_about_and_filed_against_its_project(
    ctx, monkeypatch
):
    """A host collector's task is named after its project, not `devkit-*`, so the pass's
    query never returned it while the tray, asking with `also=`, showed it red."""
    tasks = {"social-scraper": "logs/collector-social-scraper.log"}
    asked = []
    ran = _dt.datetime.now() - _dt.timedelta(minutes=5)
    log = ctx.devkit_dir / tasks["social-scraper"]
    log.parent.mkdir(parents=True)
    log.write_text("exit 1\n", encoding="utf-8")
    job = fix_loop.schedule_health.Job("social-scraper", True, 1, ran, None)
    monkeypatch.setattr(fix_loop.collectors, "scheduled_tasks", lambda root: tasks)
    monkeypatch.setattr(
        fix_loop.schedule_health, "query", lambda *a, also=frozenset(): asked.append(also) or [job]
    )
    [found] = fix_loop.job_findings(ctx)
    assert asked == [frozenset(tasks)]
    assert (found.kind, found.project) == (fix_loop.JOB_KIND, "social-scraper")
    assert found.detail == "social-scraper: last run failed (exit 1)"
    assert "collector-social-scraper" in Path(found.evidence).name


_WRAPPED = 'pythonw.exe "C:\\d\\scripts\\log-wrap.py" --always "Scheduled: Reconcile" -- python x'


def test_a_wrapped_jobs_failed_run_is_left_to_its_wrapper(ctx):
    """`log-wrap.py --always` files every failed run as `scheduled-job-failed`; the
    snapshot of the same run filed a second, `fix-pass-finding` group beside it, and
    resolving one left the other open. What only the scheduler can say -- disabled,
    stale, never ran -- is still the pass's to file."""
    ran = NOW.astimezone().replace(tzinfo=None) - _dt.timedelta(minutes=5)
    failed = fix_loop.schedule_health.Job("devkit-worktree-reconcile", True, 1, ran, None, _WRAPPED)
    assert fix_loop.job_findings(ctx, [failed]) == []
    off = fix_loop.schedule_health.Job("devkit-worktree-reconcile", False, 0, ran, None, _WRAPPED)
    [found] = fix_loop.job_findings(ctx, [off])
    assert "disabled" in found.detail


def test_a_collector_this_machine_runs_with_no_task_is_filed(ctx, monkeypatch):
    """The tray paints a run collector the scheduler has no task for red ("not scheduled
    on this machine"); the query simply omits it, so the pass had nothing to file."""
    tasks = {"social-scraper": "logs/collector-social-scraper.log"}
    monkeypatch.setattr(fix_loop.collectors, "scheduled_tasks", lambda root: tasks)
    [found] = fix_loop.job_findings(ctx)  # the fixture's scheduler returns no task at all
    assert (found.kind, found.project) == (fix_loop.COLLECTOR_KIND, "social-scraper")
    assert found.detail == "social-scraper: not scheduled on this machine"


def test_unscheduled_names_only_the_tasks_the_scheduler_did_not_list(ctx):
    tasks = {"a": "logs/collector-a.log", "b": "logs/collector-b.log"}
    assert [f.project for f in fix_loop.unscheduled(ctx, tasks, frozenset({"a"}))] == ["b"]
    assert fix_loop.unscheduled(ctx, tasks, frozenset(tasks)) == []


def test_a_task_the_bulk_query_missed_but_the_scheduler_has_is_not_filed(ctx, monkeypatch):
    """9f5249cb: social-scraper's task was registered and mid-run when the pass filed it
    "not scheduled on this machine". `schedule_health.query` reads a failed or timed-out
    `schtasks /Query /V` as no tasks at all, so absence from it is asked again by name."""
    asked = []

    def run(argv):
        asked.append(argv)
        return subprocess.CompletedProcess(argv, 0, "<Task/>", "")

    monkeypatch.setattr(fix_loop.collector_tasks, "run_argv", run)
    tasks = {"social-scraper": "logs/collector-social-scraper.log"}
    monkeypatch.setattr(fix_loop.collectors, "scheduled_tasks", lambda root: tasks)
    assert fix_loop.job_findings(ctx) == []  # the fixture's bulk query lists nothing
    assert [argv[argv.index("/TN") + 1] for argv in asked] == ["social-scraper"]


# Verbatim from the tray on 2026-10-03: ibkr_trader's reddit job 39 runs into failing on
# credentials never set, `devkit-collectors` exiting 0 over it, and no pass ever filing it.
_IBKR_HEALTH = (
    "health check failing -- exit 1: health artifact: logs/scheduler-health.json "
    "(written 2026-10-03T19:47:51.238551+00:00)"
)


def test_a_collector_the_tray_shows_failing_is_filed_against_its_project(ctx):
    rows = [
        ("collector: ibkr_trader", fix_loop.collectors.WARN, _IBKR_HEALTH),
        ("collector: sports_betting", fix_loop.collectors.OK, "running (Up 20 hours)"),
    ]
    [found] = fix_loop.collector_findings(ctx, rows)
    assert (found.kind, found.project) == (fix_loop.COLLECTOR_KIND, "ibkr_trader")
    assert found.detail == "ibkr_trader: health check failing", "no timestamp in the group key"
    assert "scheduler-health.json" in found.command, "the particulars ride in the command"
    assert found.evidence == str(ctx.devkit_dir / "logs" / "collectors.log")


def test_each_unhealthy_job_a_collector_names_is_its_own_group(ctx):
    """6b140f4e: `social` failing on a missing boto3 shared one group with `reddit`'s
    fixed failure, so the triage log called a new cause "RECURRED ... that fix did not
    hold". The jobs the project names ride in the detail; the particulars still do not."""
    social = "health check failing: social -- exit 1: health artifact (written 2026-10-04)"
    [found] = fix_loop.collector_findings(
        ctx, [("collector: ibkr_trader", fix_loop.collectors.WARN, social)]
    )
    assert found.detail == "ibkr_trader: health check failing: social"
    _row, made = _resolved_collector(ctx)
    old = {"ibkr_trader": {"ok": False, fix_loop.collectors.CODE_AT: made - 86400}}
    named = ("collector: ibkr_trader", fix_loop.collectors.WARN, social)
    assert len(fix_loop.collector_findings(ctx, [named], old)) == 1, "a job no fix covered"
    fix_findings.record_all([found], [], ctx.devkit_dir)
    [item] = triage.open_items(triage.load(ctx.devkit_dir))
    triage.resolve([item.id], "the image installs the archive extra", root=ctx.devkit_dir)
    [*_, made] = [i for i in triage.load(ctx.devkit_dir) if i.event == triage.RESOLVED_EVENT]
    old[found.project][fix_loop.collectors.CODE_AT] = (
        _dt.datetime.fromisoformat(made.stamp).timestamp() - 86400
    )
    assert fix_loop.collector_findings(ctx, [named], old) == [], "weighed against its own fix"


@pytest.mark.parametrize(
    ("detail", "state"),
    [
        ("not running (Exited (1) 3 hours ago)", "not running"),
        ("no container -- see logs/collectors.log", "no container"),
    ],
)
def test_a_collector_findings_detail_survives_its_recurrences(ctx, detail, state):
    [found] = _lasting(ctx, ("collector: x", fix_loop.collectors.FAIL, detail))
    assert found.detail == f"x: {state}"


def _read_at(ctx, minutes: float, row, health=None) -> list:
    """What a pass `minutes` after `ctx`'s own reads off `row`."""
    now = ctx.now + _dt.timedelta(minutes=minutes)
    return fix_loop.collector_findings(dataclasses.replace(ctx, now=now), [row], health)


def _lasting(ctx, row, health=None) -> list:
    """What the pass files for a down `row` it first read `DOWN_GRACE` ago."""
    grace = fix_loop.collectors.DOWN_GRACE / 60
    assert _read_at(ctx, -grace, row, health) == [], "a first sight of it is held"
    return _read_at(ctx, 0, row, health)


@pytest.mark.parametrize(
    "detail",
    [
        "not running (Exited (137) 3 seconds ago)",
        "not running (Created)",
        "no container -- see logs/collectors.log",
    ],
)
def test_a_container_read_mid_recreate_is_not_filed(ctx, detail):
    """2fbcf10e: ibkr_trader's Tasks page ran `docker compose up -d --build app`, and the
    fix pass read the row in the seconds between the old container and the new. 3cc7de43
    had excused only the collectors pass's own redeploys (`collectors.IN_PASS`), and this
    was not one, so the group came back."""
    down = ("collector: ibkr_trader", fix_loop.collectors.FAIL, detail)
    up = ("collector: ibkr_trader", fix_loop.collectors.OK, "running (Up 6 minutes)")
    assert _read_at(ctx, 0, down) == []
    assert _read_at(ctx, 10, up) == []
    assert _read_at(ctx, 60, down) == [], "another recreate, not an hour of being down"


def test_a_collector_still_down_past_the_grace_is_filed_in_whatever_state(ctx):
    """`collectors.py maintain` had its turns and it is down yet: crashing on each start,
    or on a PC whose collectors job is not running. An engine silent in between says
    nothing of the container, so it does not start the clock again."""
    fail = fix_loop.collectors.FAIL
    name = "collector: ibkr_trader"
    grace = fix_loop.collectors.DOWN_GRACE / 60
    assert _read_at(ctx, 0, (name, fail, "no container -- see logs/collectors.log")) == []
    assert _read_at(ctx, 5, (name, fail, fix_loop.collectors.NOT_ANSWERING)) == []
    crashed = (name, fail, "not running (Exited (1) 2 seconds ago)")
    assert _read_at(ctx, grace - 1, crashed) == []
    assert [f.detail for f in _read_at(ctx, grace, crashed)] == ["ibkr_trader: not running"]


def test_one_collector_down_starts_no_other_s_clock(ctx):
    fail = fix_loop.collectors.FAIL
    assert _read_at(ctx, -60, ("collector: x", fail, "not running (Exited (1))")) == []
    assert _read_at(ctx, 0, ("collector: y", fail, "not running (Exited (1))")) == []


def test_a_read_only_pass_starts_no_down_clock(ctx):
    looking = dataclasses.replace(ctx, mode=fix_cycle.OFF)
    assert not looking.writes
    row = ("collector: x", fix_loop.collectors.FAIL, "not running (Exited (1))")
    assert _read_at(looking, -60, row) == []
    assert _read_at(ctx, 0, row) == []


def test_a_verdict_failing_on_name_lookups_is_held_for_a_grace(ctx):
    """10e70909, 33ac7b6f, 25193b9f: ibkr_trader's and sports_betting's verdicts from a
    night without DNS, filed though no session could act on them, and failing on until
    each daily job's next run. Held for `UNRESOLVED_GRACE`; a container still unable to
    resolve past it is filed."""
    row = ("collector: ibkr_trader", fix_loop.collectors.WARN, _IBKR_HEALTH)
    now = ctx.now.timestamp()
    lately = {"ibkr_trader": {"ok": False, fix_loop.collectors.UNRESOLVED_SINCE: now - 3600}}
    assert fix_loop.collector_findings(ctx, [row], lately) == []
    long_ago = now - fix_loop.collectors.UNRESOLVED_GRACE - 1
    lasting = {"ibkr_trader": {"ok": False, fix_loop.collectors.UNRESOLVED_SINCE: long_ago}}
    assert len(fix_loop.collector_findings(ctx, [row], lasting)) == 1


def test_a_job_that_failed_once_is_held_until_it_has_failed_for_a_grace(ctx):
    """dcaa302c: ibkr_trader's `social` job failed one poll on a PC mid-update, and the
    next loaded; it was filed in between."""
    row = ("collector: ibkr_trader", fix_loop.collectors.WARN, _IBKR_HEALTH)
    now = ctx.now.timestamp()
    old = now - fix_loop.collectors.FAILING_GRACE - 1

    def found(since):
        health = {"ibkr_trader": {"ok": False, fix_loop.collectors.FAILING_SINCE: since}}
        return fix_loop.collector_findings(ctx, [row], health)

    assert found({"social": now - 600}) == []
    assert len(found({"social": old})) == 1
    assert len(found({"reddit": now - 600, "social": old})) == 1, "one lasting job is enough"
    assert len(found({})) == len(found(None)) == 1, "a record from before the times is filed"


def test_a_verdict_naming_an_offline_tailnet_peer_awaits_a_person(ctx):
    """30c7c9d5: ibkr_trader's `social` job failed on desktop-b9fc8vp being off, and each
    retirement of its group drew the next fixer. The verdict's step rides on the detail,
    where `triage.person_step` reads it, so the group awaits the person instead."""
    row = ("collector: ibkr_trader", fix_loop.collectors.WARN, _IBKR_HEALTH)
    step = "power on desktop-b9fc8vp (100.76.121.58) and let it rejoin the tailnet"
    health = {"ibkr_trader": {"ok": False, fix_loop.collectors.OFFLINE_PEER_STEP: step}}
    [found] = fix_loop.collector_findings(ctx, [row], health)
    assert found.detail.endswith(f" -- {triage.PERSON_STEP} {step}")
    fix_findings.record_all([found], [], ctx.devkit_dir)
    awaiting = triage.awaiting_person(triage.open_items(triage.load(ctx.devkit_dir)))
    assert list(awaiting.values()) == [step]
    down = ("collector: ibkr_trader", fix_loop.collectors.FAIL, "not running (Exited (1))")
    [other] = _lasting(ctx, down, health)
    assert triage.PERSON_STEP not in other.detail, "only a failing health verdict carries it"


def test_a_silent_engine_is_left_to_the_collectors_job_that_files_it_once(ctx):
    """5cfe1e8a, df8dd4c0: the engine being silent is the machine's, and `collectors.py
    maintain` fails on it under `log-wrap.py --always` -- once, revive and all. Read off
    the tray as well, it was one more group per project, filed mid-revive."""
    silent = [
        ("collector: ibkr_trader", fix_loop.collectors.FAIL, fix_loop.collectors.NOT_ANSWERING),
        ("collector: sports_betting", fix_loop.collectors.FAIL, "docker is not answering"),
    ]
    assert fix_loop.collector_findings(ctx, silent) == []


def _resolved_collector(ctx) -> tuple[tuple[str, str, str], float]:
    """ibkr_trader's failing health row, filed and resolved; with the resolution's time."""
    row = ("collector: ibkr_trader", fix_loop.collectors.WARN, _IBKR_HEALTH)
    fix_findings.record_all(fix_loop.collector_findings(ctx, [row]), [], ctx.devkit_dir)
    [item] = triage.open_items(triage.load(ctx.devkit_dir))
    triage.resolve([item.id], "a job not yet due is pending", root=ctx.devkit_dir)
    [made] = [i for i in triage.load(ctx.devkit_dir) if i.event == triage.RESOLVED_EVENT]
    return row, _dt.datetime.fromisoformat(made.stamp).timestamp()


def test_a_health_verdict_from_code_older_than_its_fix_does_not_reopen_it(ctx):
    """51cca249: ibkr_trader's fix merged at 22:32 and the pass refiled the group at 22:33,
    off a verdict its day-old image gave. `collectors.py` redeploys that container onto
    the fix on its next pass, and the verdict after that is the one that tests it."""
    row, made = _resolved_collector(ctx)
    old = {
        "ibkr_trader": {"ok": False, "container": "c1", fix_loop.collectors.CODE_AT: made - 86400}
    }
    assert fix_loop.collector_findings(ctx, [row], old) == []
    new = {"ibkr_trader": {"ok": False, "container": "c2", fix_loop.collectors.CODE_AT: made + 60}}
    assert len(fix_loop.collector_findings(ctx, [row], new)) == 1, "the fix ran, and failed"


@pytest.mark.parametrize(
    ("verdict", "late", "why"),
    [
        ({"held": "the checkout has uncommitted edits"}, 0, "a held redeploy can last"),
        ({}, 0, "no code time recorded: nothing to weigh"),
        ({}, 2, "past the grace: the redeploy never reached it"),
    ],
)
def test_a_health_verdict_the_redeploy_will_not_move_is_filed(ctx, verdict, late, why):
    row, made = _resolved_collector(ctx)
    code_at = {fix_loop.collectors.CODE_AT: made - 86400} if late or verdict else {}
    health = {"ibkr_trader": {"ok": False, **code_at, **verdict}}
    later = _dt.datetime.fromtimestamp(made, _dt.UTC) + late * fix_loop.REDEPLOY_GRACE
    now = dataclasses.replace(ctx, now=later)
    assert len(fix_loop.collector_findings(now, [row], health)) == 1, why


def test_only_a_health_row_is_weighed_against_its_verdict(ctx):
    """A container that is down is down whatever code its last verdict ran."""
    _row, made = _resolved_collector(ctx)
    down = ("collector: ibkr_trader", fix_loop.collectors.FAIL, "not running (Exited (1))")
    old = {"ibkr_trader": {"ok": False, fix_loop.collectors.CODE_AT: made - 86400}}
    assert len(_lasting(ctx, down, old)) == 1


def test_the_read_back_reads_the_verdicts_the_rows_were_drawn_from(ctx, monkeypatch):
    row, made = _resolved_collector(ctx)
    monkeypatch.setattr(fix_loop.collectors, "status_rows", lambda root: [row])
    monkeypatch.setenv("DEVKIT_DIR", str(ctx.devkit_dir))
    record = {"ibkr_trader": {"ok": False, fix_loop.collectors.CODE_AT: made - 86400}}
    path = ctx.devkit_dir / fix_loop.collectors.HEALTH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record), encoding="utf-8")
    assert fix_loop.collector_findings(ctx) == []


def test_the_read_back_files_a_failing_collector(ctx, monkeypatch):
    row = ("collector: ibkr_trader", fix_loop.collectors.WARN, _IBKR_HEALTH)
    monkeypatch.setattr(fix_loop.collectors, "status_rows", lambda root: [row])
    journal = fix_findings.Journal(ctx.devkit_dir)
    fix_loop.close(ctx, journal)
    assert [f.project for f in journal.findings if f.kind == fix_loop.COLLECTOR_KIND] == [
        "ibkr_trader"
    ]


def test_a_job_the_scheduler_only_remembers_failing_is_not_filed(ctx, monkeypatch):
    monkeypatch.setattr(
        fix_loop.schedule_health,
        "artifact_hint",
        lambda *a, **k: (
            " -- x is empty and was rewritten later: a later pass finished clean "
            "and the scheduler is reporting history"
        ),
    )
    job = _job("devkit-upgrade-projects", 2, NOW - _dt.timedelta(hours=9))
    assert fix_loop.job_findings(ctx, [job]) == []


def test_the_files_sessions_are_told_to_write_are_the_files_the_pass_reads():
    """Prose has no compiler: the channel the ship intent reference, the engineering rule and every
    fixer prompt name must be the path `fix_reports` reads, or the lines go nowhere."""
    root = Path(__file__).resolve().parents[1]
    channel = fix_reports.FRICTION_FILE.as_posix()
    for doc in (".claude/ship-intent.md", ".claude/rules/engineering.md"):
        assert channel in (root / doc).read_text(encoding="utf-8"), doc
    assert channel in fix_loop.fix_findings.__doc__ or channel in fix_reports.__doc__


def test_the_ship_intent_reference_adds_to_the_friction_file_rather_than_replacing_it():
    """ "Write one line per thing" read as the Write tool: a resolver replaced the two lines
    a live ledger sweep had left in the same tree, which only survived because that
    sweep noticed and put them back."""
    root = Path(__file__).resolve().parents[1]
    skill = " ".join((root / ".claude/ship-intent.md").read_text(encoding="utf-8").split())
    assert "add one line per thing" in skill and "keeping the lines already there" in skill
    # Every unattended session finishes through it, not only a fixer the prompt told.
    assert "`fixed on this branch`" in skill and fix_reports.fixed_here("fixed on this branch")


def test_a_tree_another_session_is_live_in_is_busy_and_the_pass_own_session_is_not(
    ctx, monkeypatch
):
    path = tree(
        ctx,
        monkeypatch,
        sent=NOW - _dt.timedelta(minutes=20),
        transcript_age=_dt.timedelta(minutes=10),
    )
    closed, _ = close(ctx)
    assert closed.busy == {}, "the stamped session working in its own tree is in flight, not busy"
    resident = fix_reports.transcript_dir(path) / "resident.jsonl"
    resident.write_text(
        f'{{"timestamp": "{(NOW - _dt.timedelta(days=1)).isoformat()}"}}\n'
        f'{{"timestamp": "{(NOW - _dt.timedelta(minutes=2)).isoformat()}"}}\n',
        encoding="utf-8",
    )
    closed, _ = close(ctx)
    assert closed.busy == {("carameli", "agent/x-0919"): str(path)}


def test_an_older_copy_of_a_carried_session_holds_its_branch(ctx, monkeypatch):
    """Another PC went on with the session, so a fixer in this tree would push the older."""
    path = tree(
        ctx,
        monkeypatch,
        sent=NOW - _dt.timedelta(minutes=20),
        transcript_age=_dt.timedelta(minutes=10),
    )
    monkeypatch.setattr(fix_loop.carried_sessions, "not_for_a_fixer", lambda tree: "away went on")
    closed, _ = close(ctx)
    held = closed.busy[("carameli", "agent/x-0919")]
    assert str(path) in held and "away went on" in held


def test_an_intent_in_an_older_copy_is_held_not_shipped(tmp_path, monkeypatch):
    gone = fix_loop.carried_sessions.Gone(fix_loop.carried_sessions.OLDER, "away went on")
    monkeypatch.setattr(fix_loop, "still_working", lambda busy, tree, now: False)
    monkeypatch.setattr(fix_loop, "outran_intent", lambda tree, now: "")
    monkeypatch.setattr(fix_loop.carried_sessions, "gone_on", lambda tree: gone)
    assert fix_loop.why_held(frozenset(), tmp_path, NOW) == "away went on"


def test_a_recent_transcript_whose_session_the_listing_shows_gone_holds_nothing(ctx, monkeypatch):
    """The 2026-10-11 rehearsal held data-lake #66 and ibkr_trader #116 behind sessions
    that had ended twenty minutes before: `claude agents` listed none in either tree,
    and only the transcripts' age said anyone was there."""
    path = tree(
        ctx,
        monkeypatch,
        sent=NOW - _dt.timedelta(minutes=20),
        transcript_age=_dt.timedelta(minutes=10),
    )
    resident = fix_reports.transcript_dir(path) / "resident.jsonl"
    resident.write_text(
        f'{{"timestamp": "{(NOW - _dt.timedelta(minutes=2)).isoformat()}"}}\n', encoding="utf-8"
    )
    elsewhere = {"kind": "interactive", "pid": 1, "cwd": str(ctx.root / "other"), "status": "idle"}
    monkeypatch.setattr(fix_loop, "session_listing", lambda: [elsewhere])
    closed, _ = close(ctx)
    assert closed.busy == {}, "nobody listed in the tree: the transcript's session has left"
    here = {**elsewhere, "cwd": str(path)}
    monkeypatch.setattr(fix_loop, "session_listing", lambda: [elsewhere, here])
    closed, _ = close(ctx)
    assert closed.busy == {("carameli", "agent/x-0919"): str(path)}, "idle, but present"


def _git(tree: Path, *argv: str) -> str:
    who = ["-c", "user.name=t", "-c", "user.email=t@t"]
    done = subprocess.run(
        ["git", *who, *argv], cwd=tree, capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


def _pushed_tree(path: Path, branch: str) -> None:
    """`path` as `/land` leaves it: one commit on `branch`, origin's ref at that commit,
    and `logs/` ignored, as every project ignores it."""
    _git(path, "init", "-q", "-b", branch)
    (path / ".gitignore").write_text("logs/\n", encoding="utf-8")
    _git(path, "add", ".gitignore")
    _git(path, "commit", "-q", "-m", "work")
    _git(path, "update-ref", f"refs/remotes/origin/{branch}", "HEAD")


def test_an_idle_session_over_a_clean_pushed_tree_holds_nothing(ctx, monkeypatch):
    """d2-trader #32, 2026-11-25: `/land` told the person the pass would resolve the
    conflict, and its idle session, still open in the PR's tree, held that tree as
    "a session is working in" for hours. Compacting it restarted the hold."""
    path = tree(
        ctx,
        monkeypatch,
        sent=NOW - _dt.timedelta(minutes=20),
        transcript_age=_dt.timedelta(minutes=10),
    )
    _pushed_tree(path, "agent/x-0919")
    resident = fix_reports.transcript_dir(path) / "resident.jsonl"
    resident.write_text(
        f'{{"timestamp": "{(NOW - _dt.timedelta(minutes=2)).isoformat()}"}}\n', encoding="utf-8"
    )
    idle = {"kind": "interactive", "pid": 1, "cwd": str(path), "status": "idle"}
    monkeypatch.setattr(fix_loop, "session_listing", lambda: [idle])
    closed, _ = close(ctx)
    assert closed.busy == {}, "idle, clean and pushed: nothing a fixer could race"

    busy = {**idle, "status": "busy"}
    monkeypatch.setattr(fix_loop, "session_listing", lambda: [busy])
    closed, _ = close(ctx)
    assert closed.busy == {("carameli", "agent/x-0919"): str(path)}, "busy is present"

    monkeypatch.setattr(fix_loop, "session_listing", lambda: [idle])
    (path / "edit.py").write_text("x = 1\n", encoding="utf-8")
    closed, _ = close(ctx)
    assert closed.busy == {("carameli", "agent/x-0919"): str(path)}, "uncommitted work"


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [{"kind": "interactive", "pid": 1, "cwd": "elsewhere", "status": "idle"}],
        [{"kind": "background", "cwd": "HERE", "state": "idle"}],
    ],
    ids=["listing-could-not-say", "nobody-listed-here", "listed-with-no-process"],
)
def test_left_nothing_needs_a_live_idle_session_listed_in_the_tree(tmp_path, rows):
    _pushed_tree(tmp_path, "b")
    rows = [{**row, "cwd": str(tmp_path)} if row["cwd"] == "HERE" else row for row in rows]
    assert not fix_loop.left_nothing(rows, tmp_path, "b")


def test_left_nothing_refuses_a_commit_origin_does_not_have(tmp_path):
    _pushed_tree(tmp_path, "b")
    row = {"kind": "interactive", "pid": 1, "cwd": str(tmp_path), "status": "idle"}
    assert fix_loop.left_nothing([row], tmp_path, "b")
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "later")
    assert not fix_loop.left_nothing([row], tmp_path, "b"), "ahead of origin: unpushed work"
    assert not fix_loop.left_nothing([row], tmp_path, "other"), "no origin ref for the branch"


def test_the_pass_own_session_that_finished_does_not_hold_its_tree(ctx, monkeypatch):
    """Round four's rehearsal held six branches as "a session is working in" -- each by
    the very fixer whose intent this same pass was shipping. The stamped session is never
    another session, working or done."""
    path = tree(
        ctx,
        monkeypatch,
        sent=NOW - _dt.timedelta(minutes=40),
        transcript_age=_dt.timedelta(minutes=5),
    )
    (path / "logs" / "ship-intent.md").write_text("S\n", encoding="utf-8")
    closed, _ = close(ctx)
    assert closed.finished == [str(path)] and closed.busy == {}


def test_a_finished_or_dead_sessions_idle_process_is_stopped_and_a_working_one_is_not(
    ctx, monkeypatch
):
    """Fourteen finished fixers were still alive after two supervised runs."""
    path = tree(ctx, monkeypatch, sent=NOW - _dt.timedelta(hours=2))  # never started
    closed, _ = close(ctx)
    assert closed.finished == [str(path)] and closed.stopped == [f"x in {path}"]
    tree(
        ctx,
        monkeypatch,
        sent=NOW - _dt.timedelta(minutes=20),
        transcript_age=_dt.timedelta(minutes=5),
    )
    closed, _ = close(ctx)
    assert closed.finished == [] and closed.stopped == []


def test_a_live_session_idle_on_a_background_task_is_a_fixer_working(monkeypatch, tmp_path):
    """807cd4ac: past `QUIET_AFTER` the intent of a session still waiting would ship."""
    monkeypatch.setattr(fix_reports, "CLAUDE_PROJECTS", tmp_path / "projects")
    now = _dt.datetime.now(_dt.UTC)
    log = fix_reports.transcript_dir(tmp_path) / "s.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(
        f'{{"timestamp": "{(now - _dt.timedelta(hours=2)).isoformat()}"}}\n'
        '{"content":"Command running in background with ID: b8wvvlsck. Output"}\n',
        encoding="utf-8",
    )
    row = {"kind": "background", "state": "blocked", "sessionId": "s", "cwd": str(tmp_path)}
    rows = [{**row, "pid": 7}]
    monkeypatch.setattr(fix_loop, "session_listing", lambda: rows)
    assert fix_loop.bg_sessions.busy_in(fix_loop.fixers_working(), tmp_path)
    rows[:] = [row, {"kind": "background", "state": "idle", "pid": 8}]
    assert fix_loop.fixers_working() == frozenset(), "no process, or no transcript to read"


def test_still_working_is_a_busy_listing_or_a_background_task_still_out(monkeypatch, tmp_path):
    """8d2f56f5: a fixer that ended its turn to wait on its suite lists idle."""
    busy = frozenset({str(tmp_path / "listed").replace("\\", "/").lower()})
    waiting = {str(tmp_path / "waiting")}
    monkeypatch.setattr(fix_reports, "awaiting_task", lambda tree, now: str(tree) in waiting)
    assert fix_loop.still_working(busy, tmp_path / "listed", NOW)
    assert fix_loop.still_working(frozenset(), tmp_path / "waiting", NOW)
    assert not fix_loop.still_working(busy, tmp_path / "idle", NOW)


def _intent_tree(tmp_path, monkeypatch, *, live=True, intent_at=1000.0):
    """A tree with an intent written at `intent_at`, two changed files, and a session
    `live` in it or not; the fake `git status` lists both files and a deletion."""
    root = tmp_path / "tree"
    (root / "logs").mkdir(parents=True)
    intent = root / "logs" / "ship-intent.md"
    intent.write_text("Re-mirror the skill\n\nBody.\n", encoding="utf-8")
    os.utime(intent, (intent_at, intent_at))
    for name, when in (("mirror.md", 900.0), ("puddle.ts", 1100.0)):
        (root / name).write_text("x", encoding="utf-8")
        os.utime(root / name, (when, when))
    monkeypatch.setattr(
        fix_reports, "active_transcript", lambda tree, now: root / "t.jsonl" if live else None
    )
    monkeypatch.setattr(fix_loop, "session_listing", list)
    porcelain = " M mirror.md\n?? puddle.ts\n D gone.ts\n"
    calls = []

    def runner(argv, cwd=None):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=porcelain, stderr="")

    return root, runner, calls


def test_an_intent_a_live_session_has_edited_past_is_outrun(tmp_path, monkeypatch):
    """e89a0224: a devkit fixer's intent in roguelike #81's tree was shipped at 16:00
    with the half-written files the person's session there had begun at 15:56."""
    root, runner, calls = _intent_tree(tmp_path, monkeypatch)
    assert fix_loop.outran_intent(root, NOW, runner) == "puddle.ts"
    assert "--untracked-files=all" in calls[0], "a new directory is listed file by file"


def test_an_intent_is_not_outrun_once_the_session_is_quiet(tmp_path, monkeypatch):
    root, runner, calls = _intent_tree(tmp_path, monkeypatch, live=False)
    assert fix_loop.outran_intent(root, NOW, runner) == ""
    assert calls == [], "no git call for a tree nobody is in"


def test_an_intent_its_own_finished_fixer_edited_past_is_not_outrun(tmp_path, monkeypatch):
    """0be89a3f: a fixer's last edit came two seconds after its intent and its turn ended
    two minutes later, yet its transcript's age held the fix for `QUIET_AFTER`, and the
    tripwire it fixed was filed again."""
    root, runner, _ = _intent_tree(tmp_path, monkeypatch)
    here = {"pid": 5, "cwd": str(root), "sessionId": "t"}
    listing = [{"pid": 6, "kind": "interactive", "status": "idle", "cwd": str(tmp_path / "o")}]
    monkeypatch.setattr(fix_loop, "session_listing", lambda: listing)
    assert fix_loop.outran_intent(root, NOW, runner) == "", "its session has exited"
    listing.append({**here, "kind": "background", "state": "done"})
    assert fix_loop.outran_intent(root, NOW, runner) == "", "alive, with nothing in flight"
    listing[-1] = {**here, "kind": "interactive", "status": "idle"}
    assert fix_loop.outran_intent(root, NOW, runner) == "puddle.ts", "a person's, between prompts"


def test_an_intent_written_after_every_edit_is_not_outrun(tmp_path, monkeypatch):
    """The ordinary ship: the intent is the session's last write, live or not."""
    root, runner, _ = _intent_tree(tmp_path, monkeypatch, intent_at=1200.0)
    assert fix_loop.outran_intent(root, NOW, runner) == ""


def test_an_intent_the_pass_already_tried_is_not_outrun(tmp_path, monkeypatch):
    """A refused ship's own fixers rewrote files after the intent was written."""
    root, runner, _ = _intent_tree(tmp_path, monkeypatch)
    words = fix_loop.ship_intent.parse_intent("Re-mirror the skill\n\nBody.\n")
    digest = fix_loop.ship_intent.Intent("", root, "", *words).digest
    fix_loop.ship_intent.write_state(root, {"stage": "refused", "intent": digest})
    assert fix_loop.outran_intent(root, NOW, runner) == ""
    fix_loop.ship_intent.write_state(root, {"stage": "shipped", "intent": "an-older-one"})
    assert fix_loop.outran_intent(root, NOW, runner) == "puddle.ts"


def test_why_held_names_a_busy_session_before_an_outrun_intent(tmp_path, monkeypatch):
    busy = frozenset({str(tmp_path / "listed").replace("\\", "/").lower()})
    monkeypatch.setattr(fix_reports, "awaiting_task", lambda tree, now: False)
    monkeypatch.setattr(fix_loop, "outran_intent", lambda tree, now: "src/puddle.ts")
    assert fix_loop.why_held(busy, tmp_path / "listed", NOW) == (
        "its session is still working in the tree"
    )
    assert fix_loop.why_held(frozenset(), tmp_path / "other", NOW).startswith("src/puddle.ts ")
    monkeypatch.setattr(fix_loop, "outran_intent", lambda tree, now: "")
    assert fix_loop.why_held(frozenset(), tmp_path / "other", NOW) == ""


def test_outran_intent_says_nothing_without_an_intent_or_a_readable_tree(tmp_path, monkeypatch):
    root, runner, _ = _intent_tree(tmp_path, monkeypatch)

    def failing(argv, cwd=None):
        return subprocess.CompletedProcess(argv, 128, stdout="", stderr="not a repo")

    assert fix_loop.outran_intent(root, NOW, failing) == ""
    (root / "logs" / "ship-intent.md").unlink()
    assert fix_loop.outran_intent(root, NOW, runner) == ""
