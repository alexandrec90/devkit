"""`scripts/fix_stranded.py`: a stranded box is a ledger row until it is not."""

from __future__ import annotations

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
    [retired] = fix_stranded.retire_unstranded(tmp_path)
    assert retired.endswith("the last reap no longer finds the tree locked: it is gone")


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


def test_the_reap_log_is_reap_stales_own():
    source = Path(fix_stranded.__file__).with_name("reap-stale.py").read_text(encoding="utf-8")
    assert f'ARTIFACT = Path("{fix_stranded.REAP_LOG.as_posix()}")' in source


def test_retire_unstranded_with_no_report_retires_nothing(tmp_path):
    _seed(tmp_path, BOX)
    assert fix_stranded.retire_unstranded(tmp_path) == []
    assert len(triage.open_items(triage.load(tmp_path))) == 1
