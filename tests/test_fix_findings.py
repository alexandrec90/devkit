"""`scripts/fix_findings.py`: the one sink for what the fix pass could not turn green."""

from __future__ import annotations

import datetime as _dt
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from support import load_script

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import fix_findings
import fix_verify
import harness_triage as triage
import sweep


def finding(**fields) -> fix_findings.Finding:
    base = {"kind": "push-failed", "project": "carameli", "detail": "agent/x: rejected"}
    base.update(fields)
    return fix_findings.Finding(**base)


def test_the_kind_leads_the_detail_so_one_kind_recurring_is_one_ledger_group(tmp_path):
    fix_findings.record_all([finding()], [], tmp_path)
    [item] = triage.open_items(triage.load(tmp_path))
    assert item.event == fix_findings.FINDING
    assert item.detail == "push-failed: agent/x: rejected"
    assert item.project == "carameli"
    assert item.signature == fix_findings.signature(finding()), "computed the ledger's own way"


def _git_says(stdout: str, returncode: int = 0):
    def run(argv, **_):
        return subprocess.CompletedProcess(argv, returncode, stdout, "")

    return run


def test_a_finding_says_which_checkout_judged_it_and_how_old_that_code_was(tmp_path):
    """f97bc2fd: the pass ran `origin/green`, two commits behind a merged fix, and filed
    against tvshell the stall that fix had stopped. Nothing on the row said devkit's code
    had judged it, or how old that code was, so `fix_verify` read a fix that did not hold."""
    code = tmp_path / "devkit"
    code.mkdir()
    ran = fix_findings.running_code(code, _git_says("2026-11-22T10:44:39-05:00\n"))
    assert ran == (("filer", "devkit"), ("head_at", "2026-11-22T15:44:39+00:00"))
    assert fix_findings.running_code(code, _git_says("", 128)) == (), "no checkout: unsaid"
    assert fix_findings.running_code(code, _git_says("not a time")) == ()

    def hangs(argv, **_):
        raise subprocess.TimeoutExpired(argv, 10)

    assert fix_findings.running_code(code, hangs) == ()

    friction = finding(event=fix_findings.FRICTION, detail="a session's turn, not the pass's")
    fix_findings.record_all([finding(project="tvshell"), friction], [], tmp_path, code=ran)
    by_event = {item.event: item for item in triage.open_items(triage.load(tmp_path))}
    filed = by_event[fix_findings.FINDING]
    assert (filed.fields["filer"], filed.fields["head_at"]) == ("devkit", ran[1][1])
    assert filed.signature == fix_findings.signature(finding(project="tvshell")), "same group"
    merged = _dt.datetime(2026, 11, 23, 14, 37, tzinfo=_dt.UTC)
    assert fix_verify.ran_from(filed, "devkit") < merged, "the code predates the merge"
    assert "head_at" not in by_event[fix_findings.FRICTION].fields, "dated by its session"


def test_a_finding_filed_from_this_checkout_is_stamped_without_being_asked(tmp_path):
    fix_findings.record_all([finding()], [], tmp_path)
    [item] = triage.open_items(triage.load(tmp_path))
    assert item.fields["filer"] == "devkit"
    assert _dt.datetime.fromisoformat(item.fields["head_at"]).tzinfo is not None


def test_a_finding_already_open_is_not_filed_again(tmp_path):
    """A pass every half hour would otherwise file one stuck push 48 times a day."""
    assert fix_findings.record_all([finding(), finding()], [], tmp_path) == [finding()]
    items = triage.load(tmp_path)
    assert fix_findings.record_all([finding(), finding(detail="other")], items, tmp_path) == [
        finding(detail="other")
    ]
    assert len(triage.open_items(triage.load(tmp_path))) == 2


def _refused(host, port):
    raise OSError("getaddrinfo failed")


def test_a_finding_that_says_a_lookup_failed_is_not_filed_while_offline(tmp_path, monkeypatch):
    """2026-11-12: a night without DNS filed eleven `regate-failed` rows at 04:01, each
    "check your internet connection", that no session could act on."""
    offline = finding(kind="regate-failed", detail="x main -- check your internet connection")
    other = finding(detail="agent/y: rejected")
    assert fix_findings.networked([offline, other], lookup=_refused) == [other]
    answered = fix_findings.networked([offline, other], lookup=lambda host, port: [("a",)])
    assert answered == [offline, other], "a network: the lookup failing is a finding"
    monkeypatch.setattr(fix_findings.harness_events, "resolves", lambda **_: False)
    assert fix_findings.record_all([offline, other], [], tmp_path) == [other]


def test_a_batch_naming_no_lookup_asks_no_dns():
    def never(host, port):
        raise AssertionError("probed")

    assert fix_findings.networked([finding()], lookup=never) == [finding()]


def test_a_resolved_finding_that_recurs_is_filed_again(tmp_path):
    fix_findings.record_all([finding()], [], tmp_path)
    [item] = triage.open_items(triage.load(tmp_path))
    triage.resolve([item.id], "fixed", root=tmp_path)
    assert fix_findings.record_all([finding()], triage.load(tmp_path), tmp_path) == [finding()]


def test_optional_fields_are_written_only_when_set():
    assert dict(finding().fields()) == {
        "project": "carameli",
        "detail": "push-failed: agent/x: rejected",
    }
    full = dict(finding(key="k", evidence="e", command="c", agent="codex").fields())
    assert (full["key"], full["evidence"], full["command"], full["agent"]) == (
        "k",
        "e",
        "c",
        "codex",
    )


def test_at_repoints_the_evidence_only_when_there_is_some():
    one = finding(evidence="u")
    assert one.at("") is one
    assert one.at("C:/t").evidence == "C:/t"


def test_a_step_that_raises_is_a_finding_with_its_traceback_kept(tmp_path):
    journal = fix_findings.Journal(tmp_path)

    def broken():
        raise KeyError("head")

    assert journal.step("collect", broken, default="fallback") == "fallback"
    assert journal.crashed == ["collect"]
    [found] = journal.findings
    assert found.kind == "pass-step-crashed" and found.project == "devkit"
    assert "'collect' raised KeyError" in found.detail
    assert "Traceback" in Path(found.evidence).read_text(encoding="utf-8")
    assert journal.step("fine", lambda a, b=0: a + b, 1, b=2) == 3


def test_steps_a_missing_program_took_down_are_one_finding_naming_it(tmp_path):
    """8fec5e52, 2522950b, b48af335: `git` off PATH mid-reinstall crashed three steps,
    filed as three groups saying only `[WinError 2]`. One program is one finding."""
    journal = fix_findings.Journal(tmp_path)

    def needs_git():
        raise sweep.ProgramMissing("git")

    for name in ("drift", "migrate", "send"):
        journal.step(name, needs_git)
    assert journal.crashed == ["drift", "migrate", "send"], "still crashed: the pass exits red"
    assert {f.kind for f in journal.findings} == {fix_findings.PROGRAM_MISSING}
    assert len({fix_findings.signature(f) for f in journal.findings}) == 1
    assert "'git' is not on PATH" in journal.findings[0].detail
    assert journal.findings[0].command == "git"


def test_a_missing_program_back_on_path_by_filing_time_is_not_filed(tmp_path):
    gone = fix_findings.crash_finding("drift", sweep.ProgramMissing("git"), "")
    other = finding()
    assert fix_findings.present([gone, other], which=lambda _: "C:/Git/cmd/git.exe") == [other]
    slept: list[float] = []
    still = fix_findings.present([gone, other], which=lambda _: None, sleep=slept.append)
    assert still == [gone, other], "missing past the wait is filed"
    assert 0 < sum(slept) <= fix_findings.PATH_WAIT


def test_filing_waits_out_the_upgrade_that_took_the_program(tmp_path, monkeypatch):
    """c9c7e5b6: winget's four-second upgrade of `gh` crashed a step, and the finding was
    filed a second before the installer finished, so the single look found it missing."""
    slept: list[float] = []
    monkeypatch.setattr(fix_findings, "time", SimpleNamespace(sleep=slept.append))
    monkeypatch.setattr(
        fix_findings, "shutil", SimpleNamespace(which=lambda _: "gh.exe" if slept else None)
    )
    gone = fix_findings.crash_finding("revert", sweep.ProgramMissing("gh"), "")
    other = finding()
    assert fix_findings.record_all([gone, other], [], tmp_path, code=()) == [other]
    assert slept == [fix_findings.PATH_POLL]


def test_filing_waits_for_nothing_when_no_program_is_missing():
    other = finding()
    waited = fix_findings.present(
        [other], which=lambda _: None, sleep=lambda _: pytest.fail("waited")
    )
    assert waited == [other]


def test_the_wait_for_a_program_fits_what_each_pass_keeps_back():
    """Past it the pass is ended before it files anything at all."""
    fix_pass = load_script("scripts/fix-pass.py")
    ship_pass = load_script("scripts/ship-pass.py")
    assert fix_findings.PATH_WAIT < fix_pass.SEND_RESERVE_SECONDS
    ship_limit = 60 * int(load_script("scripts/install-ship-schedule.py").TIME_LIMIT[2:-1])
    assert fix_findings.PATH_WAIT < ship_limit - ship_pass.WINDOW_SECONDS


def test_an_interrupt_is_not_swallowed_as_a_finding(tmp_path):
    """Named families, not `Exception`: stopping the pass must still stop it."""
    journal = fix_findings.Journal(tmp_path)

    def interrupted():
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        journal.step("x", interrupted)


def test_a_step_past_the_deadline_is_listed_late_not_run(tmp_path):
    """The watchdog stopped two passes on 2026-10-08 with their record unwritten. Past
    the deadline a step returns its default and is named, so the pass reaches its
    record; one that keeps its own time (`always`) still runs."""
    left = [60.0]
    traced: list[str] = []
    journal = fix_findings.Journal(tmp_path, left=lambda: left[0], trace=traced.append)
    assert journal.step("collect", lambda: "read", default="none") == "read"
    left[0] = 0.0
    assert journal.step("plan", lambda: pytest.fail("ran late"), default="none") == "none"
    assert journal.step("send", lambda: "held", default="none", always=True) == "held"
    assert journal.late == ["plan"] and journal.crashed == []
    assert traced == ["collect", "send"], "only a step that runs is traced"
    assert fix_findings.Journal(tmp_path).step("x", lambda: 1) == 1, "no deadline, no skip"


def test_a_step_started_in_time_has_its_gh_calls_end_by_the_deadline(tmp_path):
    """2e2e7804: the pass's `verify` and `collect` reads started well inside its deadline
    and ran on past the watchdog's stop, each `gh` call bounded only by its own 600 s. A
    step's `sweep.run_bounded` calls now end at the deadline; `always` keeps its own."""
    journal = fix_findings.Journal(tmp_path, left=lambda: 1.0)
    hang = [sys.executable, "-c", "import time; time.sleep(60)"]
    started = time.monotonic()
    done = journal.step("collect", lambda: sweep.run_bounded(hang, sweep.GH_TIMEOUT))
    assert time.monotonic() - started < 30
    assert done.returncode == sweep.TIMED_OUT
    assert journal.step("send", lambda: sweep._until, always=True) is None
    assert sweep._until is None, "the bound ends with the step"


def test_the_pass_adds_its_own_error_classes(tmp_path):
    class ProjectError(Exception):
        pass

    def raises():
        raise ProjectError("unknown checkout")

    narrow = fix_findings.Journal(tmp_path)
    with pytest.raises(ProjectError):
        narrow.step("x", raises)
    wide = fix_findings.Journal(tmp_path, errors=(*fix_findings.STEP_ERRORS, ProjectError))
    assert wide.step("x", raises) is None and wide.crashed == ["x"]


def test_escalation_reads_back_open_then_resolved_by_the_problem_key(tmp_path):
    assert fix_findings.escalation("p", []) == fix_findings.NOT_ESCALATED
    fix_findings.record_all([finding(key="p")], [], tmp_path)
    items = triage.load(tmp_path)
    assert fix_findings.escalation("p", items).open
    assert fix_findings.escalation("q", items) == fix_findings.NOT_ESCALATED
    [item] = triage.open_items(items)
    triage.resolve([item.id], "fixed in the harness", pr="agent/x-1224", root=tmp_path)
    state = fix_findings.escalation("p", triage.load(tmp_path))
    assert not state.open and state.resolved_at and state.fixed_by == "agent/x-1224"


def test_after_compares_iso_stamps_and_everything_follows_nothing():
    assert fix_findings.after("", "2026-01-01T00:00:00+00:00")
    assert fix_findings.after("2026-01-01T00:00:00+00:00", "2026-01-02T00:00:00+00:00")
    assert not fix_findings.after("2026-01-02T00:00:00+00:00", "2026-01-01T00:00:00+00:00")
    assert fix_findings.after("a", "b"), "unparseable falls back to text order"


def test_the_triage_backlog_lists_both_new_event_names():
    """`harness_triage.TRIAGE_EVENTS` is the backlog; an event outside it is forensics."""
    assert {fix_findings.FINDING, fix_findings.FRICTION} <= set(triage.TRIAGE_EVENTS)


def test_evidence_is_kept_by_content_and_an_unwritable_place_is_no_evidence(tmp_path):
    first = fix_findings.evidence_file("Traceback: x", tmp_path, "step-collect")
    assert Path(first).read_text(encoding="utf-8") == "Traceback: x"
    assert fix_findings.evidence_file("Traceback: x", tmp_path, "step-collect") == first
    (tmp_path / "file").write_text("", encoding="utf-8")
    assert fix_findings.evidence_file("x", tmp_path / "file", "s") == ""


def test_a_rewritten_artifact_is_cited_by_a_copy_that_outlives_it(tmp_path):
    """55655d1a: a finding that cited `logs/installers.log` cited a file the next run
    rewrote. The copy is what it names; an artifact that cannot be read is cited as it
    is, and so is one whose copy cannot be written."""
    artifact = tmp_path / "installers.log"
    artifact.write_text("install-x.py: failed\n", encoding="utf-8")
    kept = fix_findings.kept(artifact, tmp_path, "installers")
    artifact.write_text("current\n", encoding="utf-8")
    assert Path(kept).read_text(encoding="utf-8") == "install-x.py: failed\n"
    assert fix_findings.kept(tmp_path / "gone.log", tmp_path, "x") == str(tmp_path / "gone.log")
    (tmp_path / "file").write_text("", encoding="utf-8")
    assert fix_findings.kept(artifact, tmp_path / "file", "x") == str(artifact)


def test_fresh_keeps_order_and_drops_duplicates_within_a_batch():
    a, b = finding(detail="a"), finding(detail="b")
    assert fix_findings.fresh([a, b, a], []) == [a, b]


def test_file_adds_to_a_journal_and_is_a_no_op_without_one(tmp_path):
    journal = fix_findings.Journal(tmp_path)
    fix_findings.file(journal, "merge-failed", "carameli", "#5: conflict", "u")
    assert journal.findings == [
        fix_findings.Finding("merge-failed", "carameli", "#5: conflict", evidence="u")
    ]
    fix_findings.file(None, "merge-failed", "carameli", "#5: conflict")


# The details as filed: 936fd498 and 91fa12f2 (two ships), e1463857 (a regate, where only
# git's hint survived), each quoting its own tree.
OWNERSHIP_DETAILS = [
    "roguelike worktree-serialized-squishing-breeze: push: C:/Users/alexa/vs-code/roguelike/"
    ".claude/worktrees/serialized-squishing-breeze/.git' is owned by: BUILTIN/Administrators "
    "(S-1-5-32-544) but the current user is: DESKTOP-B9FC8VP/alexa (S-1-5-21",
    "roguelike worktree-synchronous-marinating-hellman: push: rs/alexa/vs-code/roguelike/"
    ".claude/worktrees/synchronous-marinating-hellman/.git' is owned by: BUILTIN/Administrators "
    "(S-1-5-32-544) but the current user is: DESKTOP-B9FC8VP/alexa (S-1-5-21-30",
    "roguelike main -- FAILED to re-run the gate: git config --global --add safe.directory "
    "C:/Users/alexa/vs-code/roguelike",
]


def test_one_ownership_refusal_in_many_trees_is_one_ledger_group(tmp_path):
    """Each elevated tree filed a group of its own while one fix, pending, covered all."""
    journal = fix_findings.Journal(tmp_path)
    for detail in OWNERSHIP_DETAILS:
        fix_findings.file(journal, "ship-failed", "roguelike", detail)
    assert {f.detail for f in journal.findings} == {f"roguelike: {fix_findings.OWNERSHIP}"}
    assert len(fix_findings.record_all(journal.findings, [], tmp_path)) == 1
    kept = [Path(f.evidence).read_text(encoding="utf-8") for f in journal.findings]
    assert kept == OWNERSHIP_DETAILS, "the tree each one named is kept as its evidence"


def test_a_folded_detail_keeps_the_evidence_it_was_given(tmp_path):
    journal = fix_findings.Journal(tmp_path)
    fix_findings.file(journal, "ship-failed", "roguelike", OWNERSHIP_DETAILS[0], "C:/tree")
    assert journal.findings[0].evidence == "C:/tree"


def test_any_other_detail_is_filed_as_written():
    assert fix_findings.by_cause("carameli", "agent/x: rejected") == "agent/x: rejected"


def test_a_finding_that_names_a_branch_is_filed_settled_against_it(tmp_path):
    """4806bd8d: a complaint the corrected session fixed on its own branch is resolved
    pending that branch's merge; `fix_verify` reopens it if the branch never lands."""
    complaint = finding(kind="user-frustration", detail="why did you", settles_with="agent/y-0926")
    written = fix_findings.record_all([complaint, finding()], [], tmp_path)
    assert written == [complaint, finding()]
    items = triage.load(tmp_path)
    [still_open] = triage.open_items(items)
    assert still_open.detail == "push-failed: agent/x: rejected"
    [settled] = [i for i in items if i.event == triage.RESOLVED_EVENT]
    assert settled.fields["pr"] == "agent/y-0926"
    assert "went on to ship agent/y-0926" in settled.fields["note"]
    assert "settles_with" not in dict(complaint.fields()), "not a ledger field"


def test_a_settled_finding_is_held_to_merges_since_its_work_not_since_its_filing(tmp_path):
    """f0308756: the pass filed 1008-2's "fixed on this branch" line five minutes after
    that branch's #578 merged. Resolved as of the filing, the merge read as an older PR
    from a reused name (`fix_verify.relevant`), and the group was reopened two days on."""
    now = _dt.datetime.now(_dt.UTC)
    worked = (now - _dt.timedelta(hours=6)).isoformat(timespec="seconds")
    merged = fix_verify.Pr("MERGED", (now - _dt.timedelta(minutes=5)).isoformat(), "u/578")
    line = finding(kind="reported", detail="flaky", settles_with="agent/x-1008", since=worked)
    fix_findings.record_all([line], [], tmp_path)
    items = triage.load(tmp_path)
    [settled] = [i for i in items if i.event == triage.RESOLVED_EVENT]
    assert triage.resolved_at(settled) == worked
    later = now + fix_verify.UNLANDED_AFTER + _dt.timedelta(hours=1)
    outcome = fix_verify.verify(items, lambda where, what: [merged], tmp_path / "c.json", later)
    assert outcome.reopen == [], "the merge after the work is the fix"
    unstated = finding(kind="reported", detail="other", settles_with="agent/x-1008")
    fix_findings.record_all([unstated], [], tmp_path)
    assert triage.RESOLVED_FIELD not in triage.load(tmp_path)[-1].fields, "no since, none"


def test_stamp_of_is_a_ledger_stamp_or_nothing():
    assert fix_findings.stamp_of("2026-10-08T13:55:19Z") == "2026-10-08T13:55:19+00:00"
    assert fix_findings.stamp_of("2026-10-08T13:55:19.512+02:00") == "2026-10-08T11:55:19+00:00"
    assert fix_findings.stamp_of("2026-10-08T13:55:19") == "2026-10-08T13:55:19+00:00"
    assert fix_findings.stamp_of("yesterday") == fix_findings.stamp_of("") == ""
    assert fix_findings.stamp_of(None) == ""
    assert fix_findings.stamp_of(1_000_000_000.0) == "2001-09-09T01:46:40+00:00", "an mtime"


def test_settle_resolves_only_an_open_row_a_branch_names(tmp_path):
    complaint = finding(kind="user-frustration", detail="why did you")
    fix_findings.record_all([complaint, finding()], [], tmp_path)
    assert fix_findings.settle([complaint, finding()], tmp_path) == [], "no branch named"
    shipped = fix_findings.Finding(**{**vars(complaint), "settles_with": "agent/y-0926"})
    elsewhere = finding(detail="never filed", settles_with="agent/z-0926")
    assert len(fix_findings.settle([shipped, elsewhere], tmp_path)) == 1
    [still_open] = triage.open_items(triage.load(tmp_path))
    assert still_open.detail == "push-failed: agent/x: rejected"
