"""`scripts/fix_stranded.py`: a stranded box is a ledger row until it is not."""

from __future__ import annotations

import datetime as dt
import os
from pathlib import Path

import pytest

import fix_findings
import fix_stranded
import harness_triage as triage
import session_trees
import worktree

BOX = "devkit--fix-pr750-1111"


def _row(box: str, stranded: bool, action: str = worktree.HOLD) -> dict:
    return {
        "box": box,
        "action": action,
        "reason": "ready -- 6 commit(s), never pushed",
        "verdict": "ready",
        "pr": None,
        "pr_url": "",
        "pr_state": "",
        "checks": "",
        "age_days": 33.0,
        "stranded": stranded,
        "notes": ["a note under the box"],
    }


def _report(*rows: dict) -> str:
    """The reconcile report as the scheduled job renders it."""
    return worktree.render_reconcile({"applied": True, "boxes": list(rows), "automerge": True})


def _write(devkit: Path, text: str) -> None:
    path = devkit / fix_stranded.RECONCILE_LOG
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"# devkit worktree reconcile\n# exit=0\n\n{text}\n", encoding="utf-8")


def test_the_log_path_is_worktrees_own():
    assert fix_stranded.RECONCILE_LOG == Path(worktree.RECONCILE_LOG)


def test_stranded_boxes_reads_only_the_stranded_heading():
    text = _report(
        _row(BOX, True), _row("devkit--other-1111", True), _row("carameli--held-1213", False)
    )
    assert fix_stranded.stranded_boxes(text) == [BOX, "devkit--other-1111"]


def test_stranded_boxes_with_none_stranded_is_empty():
    assert fix_stranded.stranded_boxes(_report(_row("carameli--held-1213", False))) == []
    assert fix_stranded.stranded_boxes("") == []


@pytest.mark.parametrize(("box", "project"), [(BOX, "devkit"), ("plain", "plain")])
def test_project_of_reads_the_box_name(box, project):
    assert fix_stranded.project_of(box) == project


def test_detail_names_the_box_and_the_rescue():
    said = fix_stranded.detail(BOX)
    assert BOX in said
    assert f"worktree.py rescue {BOX} --ship" in said


def test_read_report_with_no_log_is_none(tmp_path):
    assert fix_stranded.read_report(tmp_path) is None


def test_findings_file_a_row_per_stranded_box(tmp_path):
    """The regression (fleet audit 2026-12-14): three devkit boxes on desktop-b9fc8vp sat
    stranded for 33 days in a log nobody read, with no ledger row."""
    _write(tmp_path, _report(_row(BOX, True), _row("carameli--held-1213", False)))
    [found] = fix_stranded.findings(tmp_path)
    assert (found.kind, found.project, found.detail) == (
        fix_stranded.KIND,
        "devkit",
        fix_stranded.detail(BOX),
    )


def test_findings_with_no_log_file_nothing(tmp_path):
    assert fix_stranded.findings(tmp_path) == []


def _seed(devkit: Path, *boxes: str) -> list[str]:
    lines = []
    for box in boxes:
        found = fix_findings.Finding(fix_stranded.KIND, "devkit", fix_stranded.detail(box))
        lines.append(
            fix_findings.harness_events.event_line(
                "2026-12-14T11:00:00+00:00", found.event, found.fields()
            )
        )
    (devkit / "logs").mkdir(parents=True, exist_ok=True)
    (devkit / "logs" / "harness-events.log").write_text(
        "".join(line + "\n" for line in lines), encoding="utf-8"
    )
    return lines


def test_retire_unstranded_retires_a_box_no_longer_stranded(tmp_path):
    gone, kept = _seed(tmp_path, "devkit--shipped-1111", BOX)
    _write(tmp_path, _report(_row(BOX, True)))
    [line] = fix_stranded.retire_unstranded(tmp_path)
    assert line.startswith(f"retired [{triage.item_id(gone)}] -- the last reconcile")
    left = triage.open_items(triage.load(tmp_path))
    assert [item.id for item in left] == [triage.item_id(kept)]


def _checkouts(*held: tuple[str, str, float]) -> str:
    """The reconcile report's checkout half, as `worktree` renders it."""
    rows = [{"checkout": "devkit", "held": False}]
    for project, branch, quiet in held:
        row = {"checkout": project, "branch": branch, "verdict": "ready", "held": True}
        row |= {"reason": "3 commit(s), never pushed"}
        rows.append(row | ({"stranded": True, "quiet_days": quiet} if quiet > 1 else {}))
    return "\n".join(worktree.render_checkout_sync({"rows": rows}, applied=True))


ARENA = ("sprite-arena", "agent/arena-game", 2.7)


def test_stranded_checkouts_reads_only_the_ones_marked_stranded():
    text = _checkouts(ARENA, ("devkit", "agent/in-use", 0.2))
    assert fix_stranded.stranded_checkouts(text) == [ARENA[:2]]
    assert fix_stranded.stranded_checkouts("") == []


def test_checkout_detail_is_a_fixers_step_on_one_pc(monkeypatch):
    monkeypatch.setenv(fix_findings.harness_events.HOST_ENV, "some-pc")
    said = fix_stranded.checkout_detail(*ARENA[:2])
    assert said.startswith("on some-pc the sprite-arena checkout has sat on agent/arena-game ")
    assert triage.PERSON_STEP not in said


def test_a_stranded_checkout_is_filed_until_a_report_that_read_it_drops_it(tmp_path):
    """The regression (fleet audit 2026-12-26): book-scout's brief and sprite-arena's game
    sat unpushed in their checkouts for days, with no ledger row for either."""
    _write(tmp_path, _checkouts(ARENA))
    [found] = fix_stranded.findings(tmp_path)
    assert (found.kind, found.project) == (fix_stranded.CHECKOUT_KIND, "sprite-arena")
    row = fix_findings.harness_events.event_line(
        "2026-12-26T11:00:00+00:00", found.event, found.fields()
    )
    (tmp_path / "logs" / "harness-events.log").write_text(row + "\n", encoding="utf-8")
    assert fix_stranded.retire_unstranded(tmp_path) == [], "still stranded"
    _write(tmp_path, _report())
    assert fix_stranded.retire_unstranded(tmp_path) == [], "the checkouts were not reached"
    _write(tmp_path, _checkouts())
    assert len(fix_stranded.retire_unstranded(tmp_path)) == 1


def _locked_report(monkeypatch, tree: Path) -> str:
    """The reap's own line for `tree`, as `session_trees.admin_only` words it."""
    st = session_trees
    monkeypatch.setattr(st.wt_profile, "is_elevated", lambda: False)
    monkeypatch.setattr(st.box_teardown, "unopenable", lambda path: [str(path / "a"), "b"])
    return f"session tree devkit:{tree.name}: {st.admin_only(tree)}"


def test_a_tree_only_an_administrator_can_delete_is_filed_until_it_is_gone(tmp_path, monkeypatch):
    """The fleet audit of 2026-12-24: a husk holding one empty pytest cache was named, with
    its command, in every reap's log for months, and nothing sent anyone."""
    tree = tmp_path / "groovy"
    tree.mkdir()
    log = tmp_path / fix_stranded.REAP_LOG
    log.parent.mkdir()
    line = _locked_report(monkeypatch, tree)
    log.write_text(f"# reap-stale\nnothing left behind\n{line}\n", encoding="utf-8")
    [found] = fix_stranded.findings(tmp_path)
    assert (found.kind, found.project) == (fix_stranded.LOCKED_KIND, "devkit")
    assert "devkit:groovy" in found.detail and str(tree) in found.detail
    assert triage.PERSON_STEP not in found.detail, "a fixer's step, not the owner's"

    row = fix_findings.harness_events.event_line(
        "2026-12-24T11:00:00+00:00", found.event, found.fields()
    )
    (tmp_path / "logs" / "harness-events.log").write_text(row + "\n", encoding="utf-8")
    assert fix_stranded.retire_unstranded(tmp_path) == [], "still locked"
    log.write_text("# reap-stale\nnothing left behind\n", encoding="utf-8")
    # e98da498, d081495a, 3b545daf: the failed removal touched the husk, so the reap passed
    # over it unsaid for `QUIET_HOURS`, and that silence retired the row and refiled it.
    assert fix_stranded.retire_unstranded(tmp_path) == [], "unnamed, and still on disk"
    tree.rmdir()
    [retired] = fix_stranded.retire_unstranded(tmp_path)
    assert retired.endswith("the last reap no longer finds the tree locked: it is gone")


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_still_there_reads_the_tree_off_the_commands_own_words(tmp_path, monkeypatch, platform):
    tree = tmp_path / "it's here" / "groovy"
    tree.mkdir(parents=True)
    monkeypatch.setattr(session_trees.sys, "platform", platform)
    [(name, command)] = fix_stranded.locked_trees(_locked_report(monkeypatch, tree))
    said = fix_stranded.locked_detail(name, command)
    assert fix_stranded.still_there(said)
    tree.rmdir()
    assert not fix_stranded.still_there(said)
    assert not fix_stranded.still_there("a detail naming no command")


def test_locked_trees_reads_the_tree_and_its_whole_command(tmp_path, monkeypatch):
    tree = tmp_path / "groovy"
    tree.mkdir()
    line = _locked_report(monkeypatch, tree)
    other = "session tree devkit:other: a husk a removal left behind -- removed"
    [(name, command)] = fix_stranded.locked_trees(f"{other}\n{line}\n")
    assert name == "devkit:groovy"
    assert line.endswith(f"run: {command}") and str(tree) in command
    assert fix_stranded.locked_trees("") == []


def test_locked_detail_leads_with_the_host_and_carries_the_command(monkeypatch):
    monkeypatch.setenv(fix_findings.harness_events.HOST_ENV, "some-pc")
    said = fix_stranded.locked_detail("devkit:groovy", "the-command")
    assert said.startswith("on some-pc ")
    assert "devkit:groovy" in said and "`the-command`" in said


STRANDED = f"session tree d2-trader:frolicking: {session_trees.STRANDED_SAID}: C:/a b/frolicking"


def test_stranded_trees_reads_the_reaps_own_line():
    kept = "session tree devkit:x: no PR holds its commits, but a session still in it -- kept"
    text = f"# reap-stale\n{kept}\n{STRANDED}\n"
    assert fix_stranded.stranded_trees(text) == [("d2-trader:frolicking", "C:/a b/frolicking")]
    assert fix_stranded.stranded_trees("") == []


def test_tree_detail_leads_with_the_host_and_says_what_to_do(monkeypatch):
    monkeypatch.setenv(fix_findings.harness_events.HOST_ENV, "some-pc")
    said = fix_stranded.tree_detail("d2-trader:frolicking", "C:/t")
    assert said.startswith("on some-pc the session tree d2-trader:frolicking ")
    assert "git worktree remove C:/t" in said
    assert triage.PERSON_STEP not in said, "a fixer's step, not the owner's"


UNSAVED = f"session tree roguelike:orbiting: {session_trees.UNSAVED_SAID}: C:/a b/orbiting"


def test_unsaved_work_is_filed_to_be_pushed_first_until_a_report_drops_it(tmp_path, monkeypatch):
    """The fleet audit of 2026-12-27: `mutable-orbiting-thompson` had held a whole game skin
    nobody committed since October."""
    monkeypatch.setenv(fix_findings.harness_events.HOST_ENV, "some-pc")
    log = tmp_path / fix_stranded.REAP_LOG
    log.parent.mkdir()
    log.write_text(f"# reap-stale\n{STRANDED}\n{UNSAVED}\n", encoding="utf-8")
    assert fix_stranded.stranded_trees(UNSAVED) == [], "each line is one kind's"
    [_stranded, found] = fix_stranded.findings(tmp_path)
    assert (found.kind, found.project) == (fix_stranded.UNSAVED_KIND, "roguelike")
    assert found.detail == fix_stranded.unsaved_detail("roguelike:orbiting", "C:/a b/orbiting")
    assert found.detail.index("push its branch") < found.detail.index("git worktree remove C:/a b")
    row = fix_findings.harness_events.event_line(
        "2026-12-27T11:00:00+00:00", found.event, found.fields()
    )
    (tmp_path / "logs" / "harness-events.log").write_text(row + "\n", encoding="utf-8")
    assert fix_stranded.retire_unstranded(tmp_path) == [], "still there"
    busy = "session tree roguelike:orbiting: it holds work saved nowhere else, but s1 -- kept"
    log.write_text(f"# reap-stale\n{busy}\n", encoding="utf-8")
    assert fix_stranded.retire_unstranded(tmp_path) == [], "a session in it settles nothing"
    log.write_text("# reap-stale\nnothing left behind\n", encoding="utf-8")
    assert len(fix_stranded.retire_unstranded(tmp_path)) == 1


@pytest.mark.parametrize(
    ("line", "held"),
    [
        ("session tree d2-trader:frolicking: GitHub did not say which PR -- kept", True),
        ("session trees in d2-trader: merged PRs could not be read -- all kept", True),
        ("no process table (x) -- nothing assessed", True),
        ("session tree d2-trader:frolicking-2: GitHub did not say which PR -- kept", False),
        ("session trees in d2: merged PRs could not be read -- all kept", False),
        ("session tree d2-trader:frolicking: a merged PR holds its commits -- reaped", False),
        ("nothing left behind", False),
    ],
)
def test_a_stranded_trees_row_is_retired_only_by_a_report_that_settled_it(tmp_path, line, held):
    log = tmp_path / fix_stranded.REAP_LOG
    log.parent.mkdir()
    log.write_text(f"# reap-stale\n{STRANDED}\n", encoding="utf-8")
    [found] = fix_stranded.findings(tmp_path)
    assert (found.kind, found.project) == (fix_stranded.TREE_KIND, "d2-trader")
    row = fix_findings.harness_events.event_line(
        "2026-12-25T11:00:00+00:00", found.event, found.fields()
    )
    (tmp_path / "logs" / "harness-events.log").write_text(row + "\n", encoding="utf-8")
    assert fix_stranded.retire_unstranded(tmp_path) == [], "still stranded"
    log.write_text(f"# reap-stale\n{line}\n", encoding="utf-8")
    assert fix_stranded.unjudged(f"{line}\n", found.detail) is held
    assert len(fix_stranded.retire_unstranded(tmp_path)) == (0 if held else 1)


@pytest.mark.parametrize(
    ("resolved_after", "filed"),
    [
        (5, False),  # minutes after the report: it never saw the fix
        (-1, False),  # while the job was still gathering what it wrote
        (-30, True),  # the job looked again since, and it is still so
    ],
)
@pytest.mark.parametrize("kind", [fix_stranded.TREE_KIND, fix_stranded.KIND])
def test_a_report_older_than_the_resolution_does_not_file_the_row_again(
    tmp_path, kind, resolved_after, filed
):
    """48899271 and 6d810748 (2026-12-25): the reap wrote its log at 20:15, a fixer removed
    both trees and resolved their rows at 20:20, and the pass of 20:25 read that log and
    filed both again as `RECURRED`."""
    if kind == fix_stranded.TREE_KIND:
        log = tmp_path / fix_stranded.REAP_LOG
        log.parent.mkdir()
        log.write_text(f"# reap-stale\n{STRANDED}\n", encoding="utf-8")
    else:
        log = tmp_path / fix_stranded.RECONCILE_LOG
        _write(tmp_path, _report(_row(BOX, True)))
    written = dt.datetime(2026, 12, 25, 20, 15, 35, tzinfo=dt.UTC)
    os.utime(log, (written.timestamp(), written.timestamp()))
    [found] = fix_stranded.findings(tmp_path)

    events = fix_findings.harness_events
    agent = ("agent", events.agent_name())
    row = events.event_line("2026-12-25T19:33:17+00:00", found.event, (*found.fields(), agent))
    resolved = (written + dt.timedelta(minutes=resolved_after)).isoformat(timespec="seconds")
    verdict = events.event_line(
        resolved,
        triage.RESOLVED_EVENT,
        (("ref", triage.item_id(row)), ("pr", "-"), ("note", "tree removed")),
    )
    (tmp_path / "logs" / "harness-events.log").write_text(f"{row}\n{verdict}\n", encoding="utf-8")
    assert fix_stranded.findings(tmp_path) == ([found] if filed else [])


def test_unanswered_keeps_every_finding_of_a_report_that_is_gone(tmp_path):
    found = fix_findings.Finding(fix_stranded.KIND, "devkit", fix_stranded.detail(BOX))
    assert fix_stranded.unanswered(tmp_path, fix_stranded.RECONCILE_LOG, [found]) == [found]
    assert fix_stranded.unanswered(tmp_path, fix_stranded.RECONCILE_LOG, []) == []


def test_the_reap_log_is_reap_stales_own():
    source = Path(fix_stranded.__file__).with_name("reap-stale.py").read_text(encoding="utf-8")
    assert f'ARTIFACT = Path("{fix_stranded.REAP_LOG.as_posix()}")' in source


def test_retire_unstranded_with_no_report_retires_nothing(tmp_path):
    _seed(tmp_path, BOX)
    assert fix_stranded.retire_unstranded(tmp_path) == []
    assert len(triage.open_items(triage.load(tmp_path))) == 1
